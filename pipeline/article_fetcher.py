# -*- coding: utf-8 -*-
"""P6 Article Fetcher — selective, SSRF-safe, robots-aware article-body acquisition.

Fixes the P5 blocker R-1 (audit: docs/P6_COLLECTOR_AUDIT.md): selected stories
reached MCQ grounding with headline-only RSS stubs (32–166 chars), so nothing
could be grounded and the edition fell below its story floor.  This module is
the single hardened network path for article bodies:

  * tiered domain policy (T1 official always, T2 default, T3 justify-only),
  * SSRF protection: scheme allowlist, DNS resolution with private/loopback/
    link-local/metadata/reserved IP rejection, manual redirect following with
    per-hop revalidation (DNS-rebinding mitigated where feasible),
  * robots.txt respected (never bypassed; denial recorded, RSS evidence kept),
  * strict timeouts, byte caps, content-type/status validation, bounded
    retries with backoff+jitter, per-domain and global concurrency limits,
  * deterministic extraction (no AI calls): main body, title, pub date,
    author, canonical URL, publisher, headings; JSON-LD/OG supplementary only,
  * persistent bounded cache (canonical URL + version + hash keys, TTLs,
    transient/unsafe results never cached),
  * per-story evidence records + article_acquisition metrics (Part 9).

Fetched content is UNTRUSTED DATA, never instructions: body text is stripped
of markup, filtered for boilerplate and only ever flows downstream through
the same ``raw_facts`` channel RSS summaries already use.  No JS execution.

No network access happens at import time.  All knobs are env-overridable
(ALP_FETCH_*) and accept an explicit ``cfg`` dict for tests.
"""
from __future__ import annotations

import hashlib
import importlib.util
import ipaddress
import json
import logging
import os
import random
import re
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urljoin, urlparse, urlunparse

import requests

logger = logging.getLogger("article_fetcher")

SCHEMA_VERSION = 1  # bump invalidates the whole cache (key suffix __v{N})

# P7 finding S-2 (measured 2026-12-01, docs/P7_OFFICIAL_SOURCE_AUDIT.md §3).
# The previous default
#   "AgriLearningPointBot/1.0 (+https://github.com/agri-learning-point/alp-bot; …)"
# was rejected with HTTP 403 by NIC/government WAFs on pib.gov.in, dahd.gov.in,
# dof.gov.in, niti.gov.in and india.gov.in — while the same endpoints returned 200
# to "alp-collector/1.0", the identifying UA that stage 01 already sends in
# production.  Controlled variation isolated the trigger: UA strings containing
# crawler tokens ("bot", "fetcher") or a parenthesized contact URL are blocked;
# "alp-collector/1.0", "alp-collector/2.0", "alp-collector" and "alpcollector/1.0"
# are served.  Because RobotsChecker follows RFC 9309 (401/403 on robots.txt ⇒
# disallow-all), that single header turned six official domains into
# "robots_denied" in the P6 dry-run even though no publisher restriction exists
# (pib.gov.in publishes no robots.txt at all — it answers 200 text/html).
#
# This is UA *consistency with our own sanctioned collector*, not evasion: the
# string still identifies the project, no browser UA is used for fetching,
# robots.txt is still fetched and honored on every domain, and no paywall, auth
# or access restriction is bypassed.  The old value also advertised a repository
# that does not exist; the real contact point is recorded in the registry docs:
# https://github.com/agrilearningpoint/daily-current-affairs
# Override per deployment with ALP_FETCH_UA (unchanged behaviour).
USER_AGENT_DEFAULT = "alp-collector/1.0"

# Reasons whose results must NEVER be cached (transient or unsafe).
TRANSIENT_REASONS = frozenset({
    "timeout", "connection_error", "http_429", "http_5xx", "oversize",
    "ssrf_blocked", "redirect_to_private", "wrong_content_type",
    "budget_exhausted", "deadline_exceeded", "network_disabled",
    "too_many_redirects", "dns_error",
})

HTML_CONTENT_TYPES = frozenset({
    "text/html", "application/xhtml+xml", "text/plain", "text/xml", "application/xml",
})
DOCUMENT_CONTENT_TYPES = frozenset({
    "application/pdf", "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
})

# P7 finding S-3: "form" was removed from this list.  Indian government sites on
# the NIC/ASP.NET stack wrap the ENTIRE page body in one <form runat="server">,
# so decomposing forms destroyed the whole article (measured on
# pib.gov.in/PressReleaseIframePage.aspx?PRID=2344139: 26/26 <p> inside the form
# → 0 chars extracted; after unwrapping → 2222 chars, quality 0.654).  Forms are
# now unwrapped (text kept) after their interactive controls are dropped — see
# extract_article().  "button"/"input"-style chrome is still removed.
_STRIP_TAGS = ["script", "style", "nav", "footer", "header", "aside",
               "noscript", "iframe", "svg", "figure", "figcaption", "button"]
# Interactive form controls carry no article text and are dropped before unwrapping.
_FORM_CONTROL_TAGS = ["input", "select", "textarea", "button"]
# Block-level fallback (S-3b): templates with no <p> body at all (e.g. Drupal
# apeda.gov.in/node/*, measured 0 <p> in 79 KB) can still hold real text in
# leaf div/td/section blocks.  The fallback only runs when the <p>-derived text
# is below this many chars, and every candidate passes the SAME usability,
# duplicate and quality filters — so it can never resurrect stripped chrome or
# invent content.
_FALLBACK_MIN_TEXT = 400
_FALLBACK_BLOCK_TAGS = ["div", "td", "section", "article", "main"]
# Per-block floor for the fallback.  Measured on
# www.pib.gov.in/PressReleaseDetail.aspx?PRID=2343595 (a JS-rendered shell whose
# only server-side text is accessibility chrome — "Press Enter to open the list,
# then use the arrow keys to choose."): its 7 leaf blocks are 65/63/28/8/5/4/3
# chars, so an 80-char floor rejects every one of them and the record stays
# EXTRACTION_FAILED instead of publishing UI text as evidence.  Genuine
# table-based article cells are comfortably longer.
_FALLBACK_MIN_BLOCK = 80
_BOILERPLATE_ATTR_RE = re.compile(
    r"cookie|newsletter|subscribe|related|recommended|promo(?:tion)?(?:al|ed)?|"
    r"\bad\b|ads|advert|social|share|comment|footer|nav|sidebar|banner|popup|"
    r"modal|carousel|taboola|outbrain|read-?more|whatsapp|telegram",
    re.I,
)
_NON_TEXT_RES = re.compile(
    r"copyright|all rights reserved|terms of use|privacy policy|disclaimer|"
    r"subscribe to|follow us|download the app|read more|click here|"
    r"प्रतिलिपि|सर्वाधिकार",
    re.I,
)

# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

def _env_int(name: str, default: int) -> int:
    try:
        return int(str(os.getenv(name, "")).strip() or default)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(str(os.getenv(name, "")).strip() or default)
    except ValueError:
        return default


def default_config() -> Dict[str, Any]:
    """Env-driven knobs; every value can be overridden via the cfg dict."""
    return {
        "timeout": _env_float("ALP_FETCH_TIMEOUT", 8.0),
        "story_deadline": _env_float("ALP_FETCH_STORY_DEADLINE", 20.0),
        "global_deadline": _env_float("ALP_FETCH_DEADLINE", 240.0),
        "max_bytes": _env_int("ALP_FETCH_MAX_BYTES", 2_000_000),
        "retries": _env_int("ALP_FETCH_RETRIES", 2),
        "max_redirects": _env_int("ALP_FETCH_MAX_REDIRECTS", 5),
        "concurrency": _env_int("ALP_FETCH_CONCURRENCY", 4),
        "per_domain_concurrency": _env_int("ALP_FETCH_PER_DOMAIN_CONCURRENCY", 2),
        "domain_interval": _env_float("ALP_FETCH_DOMAIN_INTERVAL", 1.0),
        "max_stories": _env_int("ALP_FETCH_MAX_STORIES", 48),
        "max_per_domain": _env_int("ALP_FETCH_MAX_PER_DOMAIN", 8),
        "reserve_depth": _env_int("ALP_FETCH_RESERVE_DEPTH", -1),  # -1 = all
        "min_evidence": _env_int("ALP_FETCH_MIN_EVIDENCE", 260),
        "skip_evidence_chars": _env_int("ALP_FETCH_SKIP_EVIDENCE", 1200),
        "text_cap": _env_int("ALP_FETCH_TEXT_CAP", 3000),
        "full_chars": _env_int("ALP_EVIDENCE_FULL_CHARS", 1200),
        "partial_chars": _env_int("ALP_EVIDENCE_PARTIAL_CHARS", 400),
        "min_quality": _env_float("ALP_EVIDENCE_MIN_QUALITY", 0.35),
        "tiers": {t.strip().removeprefix("tier") for t in
                  (os.getenv("ALP_FETCH_TIERS", "1,2") or "1,2").split(",") if t.strip()},
        "use_jina": os.getenv("ALP_FETCH_JINA", "1") != "0",
        "ua": os.getenv("ALP_FETCH_UA", "").strip() or USER_AGENT_DEFAULT,
        "cache_ttl_h": _env_float("ALP_FETCH_CACHE_TTL_H", 24.0),
        "cache_denial_ttl_h": _env_float("ALP_FETCH_CACHE_DENIAL_TTL_H", 12.0),
        "cache_max_entries": _env_int("ALP_FETCH_CACHE_MAX", 2000),
        "robots_enabled": os.getenv("ALP_FETCH_ROBOTS", "1") != "0",
        "gnews_resolve": os.getenv("ALP_FETCH_GNEWS_RESOLVE", "1") != "0",
        # P7 (owner-approved D-2): 40 -> 60.  The P7 dry-run saw 47 Google News
        # redirect links and resolved 30; 7 of the 17 unresolved ones were never
        # even attempted purely because the budget ran out.  Each resolution is one
        # batched POST to Google's own endpoint (~0.2 s measured), so 60 costs
        # seconds, not minutes.  Still bounded, still cached, still SSRF-validated.
        "gnews_resolve_max": _env_int("ALP_FETCH_GNEWS_RESOLVE_MAX", 60),
        "network_disabled": os.getenv("ALP_DISABLE_NETWORK", "0") == "1",
    }


DEFAULT_DOMAIN_POLICY: Dict[str, Any] = {
    # Hard-blocked domains (never fetched regardless of tier).
    "deny": [],
    # T3 domains allowed only with an explicit justification.
    "t3_allow": {},          # {"example.com": {"reason": "..."}}
    "per_domain_max": {},    # {"example.com": 4}
}


def load_domain_policy(root: Optional[Path] = None) -> Dict[str, Any]:
    """config/domain_policy.json (optional) merged over the safe defaults."""
    policy = json.loads(json.dumps(DEFAULT_DOMAIN_POLICY))
    if root is None:
        root = Path(os.environ.get("ALP_ROOT", os.getcwd()))
    path = Path(root) / "config" / "domain_policy.json"
    if path.exists():
        try:
            override = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(override, dict):
                for key in ("deny", "t3_allow", "per_domain_max"):
                    if key in override:
                        policy[key] = override[key]
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("[fetcher] domain policy unreadable (%s); using defaults", exc)
    return policy


# --------------------------------------------------------------------------- #
# Shared predicates (single definition of "boilerplate" — stage 01 module)
# --------------------------------------------------------------------------- #

_SF_MODULE = None


def _sf():
    """Lazy file-based load of pipeline/01_source_fetch.py (digit-prefixed name)."""
    global _SF_MODULE
    if _SF_MODULE is None:
        path = Path(__file__).resolve().parent / "01_source_fetch.py"
        spec = importlib.util.spec_from_file_location("alp_source_fetch_shared", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _SF_MODULE = module
    return _SF_MODULE


def _clean_url(url: str) -> str:
    try:
        return _sf().clean_url(url)
    except Exception:
        return (url or "").strip()


def _is_usable_text(text: str) -> bool:
    try:
        return _sf().is_usable_article_text(text)
    except Exception:
        t = (text or "").strip()
        return bool(t) and not _NON_TEXT_RES.search(t)


def _strip_ui(text: str) -> str:
    try:
        text = _sf().strip_publisher_ui(text)
    except Exception:
        text = (text or "").strip()
    # N1: Jina markdown extraction leaks site-chrome image/link markup
    # ('![Image 3: ...](https:// /airnewsalerts ...)') into evidence text.
    # Strip it at the source before it can reach stage 12 or the AI translator.
    try:
        from pipeline.content_sanitizer import strip_markdown_media
        return strip_markdown_media(text)
    except Exception:
        return text


def _sanitize(text: str) -> str:
    try:
        return _sf().sanitize_feed_text(text)
    except Exception:
        return re.sub(r"\s+", " ", (text or "")).strip()


# --------------------------------------------------------------------------- #
# SSRF protection (Part 2.3)
# --------------------------------------------------------------------------- #

class FetchError(Exception):
    """Network/policy failure with a machine-readable reason."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


def _ip_is_unsafe(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True  # unparseable address → refuse
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return bool(
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
        or ip.is_reserved or ip.is_unspecified
        or str(ip) == "169.254.169.254"  # cloud metadata (also link-local)
    )


def validate_url_safe(url: str, resolver: Optional[Callable] = None) -> Tuple[bool, str]:
    """(ok, reason). Scheme allowlist + DNS resolution + IP-range rejection.

    Every resolved address must be public; one unsafe address fails the host.
    ``resolver`` is injectable for tests (defaults to socket.getaddrinfo).
    """
    if not url or not isinstance(url, str):
        return False, "invalid_url"
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        return False, "invalid_url"
    host = parsed.hostname
    if not host:
        return False, "invalid_url"
    if host.lower() in ("localhost", "metadata.google.internal", "instance-data"):
        return False, "ssrf_blocked"
    # IP literal?
    try:
        ipaddress.ip_address(host)
        is_literal = True
    except ValueError:
        is_literal = False
    if is_literal:
        if _ip_is_unsafe(host):
            return False, "ssrf_blocked"
        return True, ""
    resolve = resolver or socket.getaddrinfo
    try:
        infos = resolve(host, parsed.port or (443 if parsed.scheme == "https" else 80),
                        proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, OSError):
        return False, "dns_error"
    if not infos:
        return False, "dns_error"
    for info in infos:
        addr = info[4][0] if isinstance(info[4], tuple) else info[4]
        if _ip_is_unsafe(str(addr).split("%")[0]):
            return False, "ssrf_blocked"
    return True, ""


# --------------------------------------------------------------------------- #
# safe_get — the only network primitive
# --------------------------------------------------------------------------- #

class FetchResult:
    __slots__ = ("status", "content_type", "body", "final_url", "redirects",
                 "elapsed_ms", "headers")

    def __init__(self, status: int, content_type: str, body: bytes,
                 final_url: str, redirects: int, elapsed_ms: int,
                 headers: Optional[Dict[str, str]] = None):
        self.status = status
        self.content_type = content_type
        self.body = body
        self.final_url = final_url
        self.redirects = redirects
        self.elapsed_ms = elapsed_ms
        self.headers = headers or {}


def _read_capped(resp: Any, max_bytes: int) -> bytes:
    chunks: List[bytes] = []
    total = 0
    iterator: Optional[Iterable[bytes]] = None
    try:
        iterator = resp.iter_content(8192)
    except Exception:
        iterator = None
    if iterator is not None:
        for chunk in iterator:
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                raise FetchError("oversize", f">{max_bytes} bytes")
            chunks.append(chunk)
        return b"".join(chunks)
    body = getattr(resp, "content", b"") or b""
    if len(body) > max_bytes:
        raise FetchError("oversize", f">{max_bytes} bytes")
    return body


def safe_get(url: str, *, cfg: Dict[str, Any], max_bytes: Optional[int] = None,
             timeout: Optional[float] = None, resolver: Optional[Callable] = None,
             accept: str = "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
             ) -> FetchResult:
    """SSRF-safe GET with manual redirect validation and a hard byte cap.

    Raises FetchError with a machine-readable reason; never returns unsafe
    content.  Each redirect hop re-runs full scheme+DNS+IP validation
    (DNS-rebinding mitigation where feasible: validation happens immediately
    before each request; a residual TOCTOU window is documented).
    """
    max_bytes = max_bytes or cfg["max_bytes"]
    timeout = timeout if timeout is not None else cfg["timeout"]
    current = url
    redirects = 0
    started = time.monotonic()
    while True:
        ok, reason = validate_url_safe(current, resolver=resolver)
        if not ok:
            raise FetchError(reason if redirects == 0 else "redirect_to_private", current[:200])
        headers = {"User-Agent": cfg.get("ua") or USER_AGENT_DEFAULT, "Accept": accept}
        try:
            resp = requests.get(current, headers=headers, timeout=(min(4.0, timeout), timeout),
                                stream=True, allow_redirects=False)
        except requests.Timeout as exc:
            raise FetchError("timeout", str(exc)[:120]) from exc
        except requests.RequestException as exc:
            raise FetchError("connection_error", f"{type(exc).__name__}: {str(exc)[:120]}") from exc
        status = int(getattr(resp, "status_code", 0) or 0)
        if status in (301, 302, 303, 307, 308):
            location = (getattr(resp, "headers", {}) or {}).get("Location", "")
            try:
                resp.close()
            except Exception:
                pass
            if not location:
                raise FetchError("connection_error", "redirect without Location")
            redirects += 1
            if redirects > int(cfg.get("max_redirects", 5)):
                raise FetchError("too_many_redirects", current[:200])
            current = urljoin(current, location)
            continue
        resp_headers = dict(getattr(resp, "headers", {}) or {})
        content_type = str(resp_headers.get("Content-Type", "")).split(";")[0].strip().lower()
        body = _read_capped(resp, max_bytes)
        try:
            resp.close()
        except Exception:
            pass
        return FetchResult(status, content_type, body,
                           str(getattr(resp, "url", current) or current),
                           redirects, int((time.monotonic() - started) * 1000),
                           headers=resp_headers)


# --------------------------------------------------------------------------- #
# robots.txt (Part 2.4) — respected, never bypassed
# --------------------------------------------------------------------------- #

class RobotsChecker:
    """Per-run robots.txt cache; verdicts persistable via the article cache."""

    def __init__(self, cfg: Dict[str, Any], cache: Optional["ArticleCache"] = None,
                 resolver: Optional[Callable] = None):
        self.cfg = cfg
        self.cache = cache
        self.resolver = resolver
        self._parsers: Dict[str, Any] = {}
        self._lock = threading.Lock()

    def _parser_for(self, base: str) -> Optional[Any]:
        from urllib.robotparser import RobotFileParser
        with self._lock:
            if base in self._parsers:
                return self._parsers[base]
        rp = RobotFileParser()
        rp.default_entry = "*"
        body = None
        cache_key = f"robots::{base}"
        if self.cache is not None:
            entry = self.cache.get_raw(cache_key)
            if entry is not None:
                body = entry.get("robots_body")
        if body is None:
            if not self.cfg.get("robots_enabled", True):
                rp.allow_all = True
            else:
                try:
                    result = safe_get(base, cfg={**self.cfg, "max_bytes": 65_536},
                                      timeout=min(5.0, float(self.cfg["timeout"])),
                                      resolver=self.resolver, accept="text/plain,*/*")
                    if result.status == 200 and result.content_type.startswith(("text/", "application/xml")):
                        body = result.body.decode("utf-8", "replace")[:65_536]
                    elif result.status in (401, 403):
                        body = "User-agent: *\nDisallow: /\n"  # protected → treat as disallow-all
                    else:
                        body = ""  # 404/410 or other → no restrictions published
                except FetchError:
                    body = ""  # unreachable robots.txt → proceed (RFC 9309 §2.3.1.2)
                if self.cache is not None:
                    self.cache.put_raw(cache_key, {"robots_body": body},
                                       ttl_h=float(self.cfg.get("cache_denial_ttl_h", 12.0)))
        try:
            rp.parse((body or "").splitlines())
        except Exception:
            rp.allow_all = True
        with self._lock:
            self._parsers[base] = rp
        return rp

    def allowed(self, url: str) -> Tuple[bool, str, float]:
        """(allowed, reason, crawl_delay_seconds)."""
        parsed = urlparse(url)
        base = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
        rp = self._parser_for(base)
        if rp is None:
            return True, "", 0.0
        try:
            delay = rp.crawl_delay(self.cfg.get("ua") or USER_AGENT_DEFAULT) or 0.0
        except Exception:
            delay = 0.0
        delay = max(0.0, min(float(delay or 0.0), 5.0))
        try:
            if rp.can_fetch(self.cfg.get("ua") or USER_AGENT_DEFAULT, url):
                return True, "", delay
        except Exception:
            return True, "", delay  # unparseable rules → fail open (per RFC ambiguity)
        return False, "robots_denied", delay


# --------------------------------------------------------------------------- #
# Cache (Part 5)
# --------------------------------------------------------------------------- #

class ArticleCache:
    """Bounded persistent cache under {root}/data/article_cache/.

    Key = sha1(canonical_url) + "__v{SCHEMA_VERSION}".  Transient errors and
    unsafe results are never cached (TRANSIENT_REASONS).  Eviction: oldest
    fetched_at beyond cache_max_entries.
    """

    def __init__(self, root: Path, cfg: Dict[str, Any]):
        self.dir = Path(root) / "data" / "article_cache"
        self.cfg = cfg
        self.hits = 0
        self.misses = 0
        self.saves = 0
        self._lock = threading.Lock()

    # -- keys ------------------------------------------------------------ #
    @staticmethod
    def key_for(url: str) -> str:
        return hashlib.sha1((url or "").encode("utf-8")).hexdigest() + f"__v{SCHEMA_VERSION}"

    def _path(self, key: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_.]", "_", key)[:120]
        return self.dir / f"{safe}.json"

    # -- raw entries (robots etc.) ---------------------------------------- #
    def get_raw(self, key: str) -> Optional[Dict[str, Any]]:
        path = self._path(key)
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        fetched = entry.get("fetched_at") or ""
        ttl_h = float(entry.get("ttl_h") or 0.0)
        try:
            age_h = (datetime.now(timezone.utc) - datetime.fromisoformat(fetched)).total_seconds() / 3600.0
        except ValueError:
            return None
        if ttl_h and age_h > ttl_h:
            return None
        return entry

    def put_raw(self, key: str, payload: Dict[str, Any], ttl_h: float) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            entry = {"fetched_at": datetime.now(timezone.utc).isoformat(),
                     "ttl_h": ttl_h, **payload}
            tmp = self._path(key).with_suffix(".tmp")
            tmp.write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._path(key))
        except OSError as exc:
            logger.debug("[fetcher] cache write failed: %s", exc)

    # -- article records --------------------------------------------------- #
    def get(self, url: str) -> Optional[Dict[str, Any]]:
        entry = self.get_raw(self.key_for(url))
        with self._lock:
            if entry is not None:
                self.hits += 1
            else:
                self.misses += 1
        if entry is None:
            return None
        record = entry.get("record")
        if not isinstance(record, dict):
            return None
        record = dict(record)
        record["cache"] = "hit"
        # P7: these two describe the run that POPULATED the cache, not the run
        # reading it.  They are recomputed by the caller so this run's counters
        # stay internally consistent.
        record.pop("disposition", None)
        record.pop("duplicate_of", None)
        return record

    def put(self, url: str, record: Dict[str, Any]) -> bool:
        reason = str(record.get("failure_reason") or "")
        status = str(record.get("status") or "")
        if reason in TRANSIENT_REASONS or status in ("BLOCKED_UNSAFE", "NOT_ATTEMPTED"):
            return False
        if status == "FETCH_FAILED" and reason not in ("http_404", "http_410"):
            return False
        ttl = (self.cfg.get("cache_denial_ttl_h", 12.0)
               if status in ("ROBOTS_DENIED", "EXTRACTION_FAILED") or reason in ("http_404", "http_410")
               else self.cfg.get("cache_ttl_h", 24.0))
        body_hash = hashlib.sha1((record.get("text") or "").encode("utf-8")).hexdigest()
        self.put_raw(self.key_for(url), {"url": url, "record": record, "body_hash": body_hash}, ttl_h=ttl)
        with self._lock:
            self.saves += 1
        return True

    def evict_if_needed(self) -> int:
        cap = int(self.cfg.get("cache_max_entries", 2000))
        try:
            files = sorted(self.dir.glob(f"*__v{SCHEMA_VERSION}.json"))
        except OSError:
            return 0
        if len(files) <= cap:
            return 0
        def _stamp(p: Path) -> str:
            try:
                return str(json.loads(p.read_text(encoding="utf-8")).get("fetched_at") or "")
            except (OSError, json.JSONDecodeError):
                return ""
        ordered = sorted(files, key=_stamp)
        removed = 0
        for path in ordered[: len(files) - cap]:
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
        return removed


# --------------------------------------------------------------------------- #
# Extraction (Part 3) — deterministic, no AI, JSON-LD/OG supplementary only
# --------------------------------------------------------------------------- #

def _jsonld_blocks(soup) -> List[Dict[str, Any]]:
    blocks: List[Dict[str, Any]] = []
    for tag in soup.find_all("script", attrs={"type": re.compile(r"application/ld\+json", re.I)}):
        raw = tag.get_text(" ", strip=True)
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                blocks.append(node)
                graph = node.get("@graph")
                if isinstance(graph, list):
                    stack.extend(graph)
            elif isinstance(node, list):
                stack.extend(node)
    return blocks


def _jsonld_value(blocks: List[Dict[str, Any]], keys: Tuple[str, ...]) -> str:
    wanted = {k.lower() for k in keys}
    for node in blocks:
        types = node.get("@type")
        types = {types} if isinstance(types, str) else set(types or [])
        if types and not any(str(t).lower().endswith("article") for t in types):
            continue
        for key, val in node.items():
            if str(key).lower() not in wanted:
                continue
            if isinstance(val, dict):
                val = val.get("name") or val.get("@value") or ""
            if isinstance(val, list) and val:
                first = val[0]
                val = (first.get("name") if isinstance(first, dict) else first) or ""
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _meta(soup, names: Tuple[str, ...]) -> str:
    for name in names:
        tag = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"name": name})
        if tag and (tag.get("content") or "").strip():
            return tag["content"].strip()
    return ""


def _parse_date(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).isoformat()
    except ValueError:
        pass
    from email.utils import parsedate_to_datetime
    try:
        return parsedate_to_datetime(value).isoformat()
    except (TypeError, ValueError):
        return ""  # bad date → recorded as missing, never guessed


def extract_article(html_text: str, url: str, *, text_cap: int = 3000) -> Dict[str, Any]:
    """Deterministic main-body extraction. Returns dict with text/quality/metadata.

    Missing body, nav-heavy pages and empty results yield text="" — callers
    record EXTRACTION_FAILED and keep the RSS evidence.  Nothing is invented.
    """
    out: Dict[str, Any] = {
        "title": "", "text": "", "headings": [], "paragraph_count": 0,
        "factual_paragraphs": 0, "published": "", "author": "", "publisher": "",
        "canonical_url": "", "image_url": "", "quality": 0.0, "dup_ratio": 0.0,
        # P7 (S-3b): True when the leaf-block fallback supplied the body text
        # because the page had no usable <p> paragraphs.  Observability only —
        # the same quality gate and filters apply either way.
        "extraction_fallback": False,
    }
    if not html_text or not html_text.strip():
        return out
    try:
        from bs4 import BeautifulSoup
    except ImportError:  # pragma: no cover - bs4 is a pinned dependency
        return out
    soup = BeautifulSoup(html_text[:1_500_000], "html.parser")
    blocks = _jsonld_blocks(soup)

    # -- metadata (supplementary only) --
    canonical = ""
    link = soup.find("link", rel=lambda v: v and "canonical" in v)
    if link and (link.get("href") or "").strip():
        canonical = urljoin(url, link["href"].strip())
    out["canonical_url"] = canonical
    out["title"] = _sanitize(
        (soup.find("h1").get_text(" ", strip=True) if soup.find("h1") else "")
        or _meta(soup, ("og:title", "twitter:title"))
        or _jsonld_value(blocks, ("headline", "name"))
        or (soup.title.get_text(" ", strip=True) if soup.title else "")
    )[:300]
    out["published"] = _parse_date(
        _meta(soup, ("article:published_time", "og:article:published_time", "date", "pubdate"))
        or _jsonld_value(blocks, ("datePublished", "dateCreated"))
        or (soup.find("time", attrs={"datetime": True}).get("datetime")
            if soup.find("time", attrs={"datetime": True}) else "")
    )
    out["author"] = _sanitize(
        _jsonld_value(blocks, ("author",)) or _meta(soup, ("author", "article:author"))
    )[:120]
    out["publisher"] = _sanitize(
        _jsonld_value(blocks, ("publisher",))
        or _meta(soup, ("og:site_name", "application-name"))
    )[:120]
    raw_og_img = _meta(soup, ("og:image", "og:image:secure_url", "twitter:image", "twitter:image:src"))
    if raw_og_img:
        out["image_url"] = urljoin(canonical or url, raw_og_img)[:500]

    # -- P7 (S-3): unwrap page-wrapper forms, keep their text --
    # ASP.NET/NIC government templates wrap the whole body in <form runat=server>;
    # decomposing it (the P6 behaviour) lost the entire article.  Interactive
    # controls carry no article text, so they are dropped first, then the form
    # element is unwrapped so its descendants survive for paragraph collection.
    for tag in soup(_FORM_CONTROL_TAGS):
        tag.decompose()
    for form in soup.find_all("form"):
        form.unwrap()

    # -- boilerplate removal --
    for tag in soup(_STRIP_TAGS):
        tag.decompose()
    for tag in soup.find_all(attrs={"class": _BOILERPLATE_ATTR_RE}):
        tag.decompose()
    for tag in soup.find_all(attrs={"id": _BOILERPLATE_ATTR_RE}):
        tag.decompose()

    # -- body paragraphs --
    container = soup.find("article") or soup.find("main") or soup.body or soup
    raw_paras = [p.get_text(" ", strip=True) for p in container.find_all("p")]
    seen: set = set()
    paragraphs: List[str] = []
    duplicates = 0
    for para in raw_paras:
        text = _strip_ui(_sanitize(para))
        if len(text) <= 30:
            continue
        if not _is_usable_text(text) or _NON_TEXT_RES.search(text):
            continue
        key = text.lower()
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        paragraphs.append(text)

    # -- P7 (S-3b): block-level fallback for templates with no usable <p> body --
    # Measured: apeda.gov.in/node/7588 (Drupal) has 0 <p> in 79 KB, and NIC/PIB
    # pages keep body text in <td>/<div>.  The fallback only runs when the
    # <p>-derived text is still below _FALLBACK_MIN_TEXT chars, only considers
    # LEAF block containers (a block that holds other blocks or a <p>/<table>/
    # list is skipped so nothing is counted twice), and applies the identical
    # usability / duplicate / non-text filters plus the same quality gate.
    # Chrome cannot come back: nav/footer/header/aside/iframe and boilerplate
    # class/id subtrees were already decomposed above.
    fallback_used = False
    raw_blocks = 0
    if len(" ".join(paragraphs)) < _FALLBACK_MIN_TEXT:
        for el in container.find_all(_FALLBACK_BLOCK_TAGS):
            if el.find(_FALLBACK_BLOCK_TAGS + ["p", "table", "ul", "ol"]):
                continue                      # non-leaf: children are handled separately
            raw = el.get_text(" ", strip=True)
            if not raw:
                continue
            raw_blocks += 1
            text = _strip_ui(_sanitize(raw))
            if len(text) <= _FALLBACK_MIN_BLOCK:
                continue                      # too short to be article prose (UI chrome)
            if not _is_usable_text(text) or _NON_TEXT_RES.search(text):
                continue
            key = text.lower()
            if key in seen:
                duplicates += 1
                continue
            seen.add(key)
            paragraphs.append(text)
        fallback_used = raw_blocks > 0

    raw_total = len(raw_paras) + raw_blocks
    out["paragraph_count"] = raw_total
    out["factual_paragraphs"] = len(paragraphs)
    out["dup_ratio"] = round(duplicates / max(1, raw_total), 3)
    out["extraction_fallback"] = fallback_used
    out["headings"] = [h.get_text(" ", strip=True)[:160]
                       for h in container.find_all(["h2", "h3"])][:12]
    text = " ".join(" ".join(paragraphs).split())
    out["text"] = text[:text_cap]
    out["quality"] = score_quality(out)
    return out


def score_quality(extracted: Dict[str, Any]) -> float:
    """Deterministic 0–1 quality score. Char count is NOT the sole measure."""
    paragraphs = int(extracted.get("factual_paragraphs") or 0)
    chars = len(extracted.get("text") or "")
    if not paragraphs or not chars:
        return 0.0
    para_score = min(1.0, paragraphs / 6.0)                    # substance spread
    len_score = min(1.0, (chars / max(1, paragraphs)) / 220.0)  # mean paragraph richness
    volume = min(1.0, chars / 1200.0)
    penalty = float(extracted.get("dup_ratio") or 0.0)          # duplicated paragraphs
    meta_bonus = 0.1 if (extracted.get("published") or extracted.get("author")) else 0.0
    score = 0.35 * para_score + 0.3 * len_score + 0.35 * volume - penalty + meta_bonus
    return round(max(0.0, min(1.0, score)), 3)


# --------------------------------------------------------------------------- #
# Per-story acquisition
# --------------------------------------------------------------------------- #

def _domain_of(url: str) -> str:
    return (urlparse(url).hostname or "").lower().removeprefix("www.")


def _norm_tier(story: Dict[str, Any]) -> str:
    tier = str(story.get("source_tier") or story.get("tier") or "3").lower().removeprefix("tier")
    if story.get("official") is True:
        tier = "1"
    return tier if tier in {"1", "2", "3"} else "3"


def _story_id(story: Dict[str, Any]) -> str:
    sid = str(story.get("content_hash") or story.get("event_id") or "")
    if sid:
        return sid
    title = str(story.get("title") or story.get("headline_en") or "")
    link = str(story.get("link") or story.get("source_url") or "")
    return hashlib.sha1((title + "|" + link).encode("utf-8")).hexdigest()[:16]


def _story_url(story: Dict[str, Any]) -> str:
    return str(story.get("link") or story.get("source_url") or story.get("url") or "").strip()


def current_evidence_chars(story: Dict[str, Any]) -> int:
    text = str(story.get("raw_facts") or story.get("summary") or "")
    return len(text.strip())


def classify_status(chars: int, quality: float, cfg: Dict[str, Any]) -> str:
    if chars >= int(cfg["full_chars"]) and quality >= float(cfg["min_quality"]):
        return "FULL_ARTICLE"
    if chars >= int(cfg["partial_chars"]):
        return "PARTIAL_ARTICLE"
    return "RSS_ONLY"


def _base_record(story: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "story_id": _story_id(story),
        "url": _story_url(story),
        "original_url": str(story.get("original_link") or ""),
        "canonical_url": "", "final_url": "", "publisher": str(story.get("source_name") or ""),
        "title": "", "published": "", "author": "",
        "fetched_at": "", "method": "",
        "status": "NOT_ATTEMPTED", "failure_reason": "",
        # Exactly one per record (P7 Part 7); filled in by disposition_of().
        "disposition": "", "duplicate_of": "",
        "evidence_chars": 0, "quality": 0.0, "text": "",
        "headings": [], "factual_paragraphs": 0,
        "http_status": 0, "redirects": 0, "elapsed_ms": 0, "bytes": 0,
        "cache": "miss", "tier": _norm_tier(story), "official": bool(story.get("official")),
        "rss_evidence_chars": current_evidence_chars(story),
    }


def _attempt_direct(url: str, cfg: Dict[str, Any], record: Dict[str, Any],
                    resolver: Optional[Callable], story_deadline: float) -> Optional[FetchResult]:
    """Retry-wrapped safe_get. Returns None on failure (record updated)."""
    retries = max(0, int(cfg.get("retries", 2)))
    last_reason = ""
    for attempt in range(retries + 1):
        if time.monotonic() > story_deadline:
            record.update(status="FETCH_FAILED", failure_reason="deadline_exceeded")
            return None
        try:
            result = safe_get(url, cfg=cfg, resolver=resolver)
        except FetchError as exc:
            last_reason = exc.reason
            if exc.reason in ("timeout", "connection_error", "dns_error"):
                if attempt < retries:
                    time.sleep(min(4.0, 1.0 * (2 ** attempt)) * (0.5 + random.random() * 0.5))
                    continue
            record.update(status="FETCH_FAILED" if exc.reason not in ("ssrf_blocked", "redirect_to_private")
                          else "BLOCKED_UNSAFE", failure_reason=exc.reason)
            return None
        status = result.status
        record["http_status"] = status
        record["redirects"] = result.redirects
        record["final_url"] = result.final_url
        record["elapsed_ms"] = result.elapsed_ms
        record["bytes"] = len(result.body)
        if status == 200:
            return result
        if status == 429:
            if attempt < retries:
                retry_after = 0.0
                try:
                    retry_after = float((result.headers or {}).get("Retry-After", "") or 0.0)
                except ValueError:
                    retry_after = 0.0
                backoff = max(retry_after, 1.0 * (2 ** attempt)) * (0.5 + random.random() * 0.5)
                time.sleep(min(10.0, backoff))
                continue
        if status in (500, 502, 503, 504) and attempt < retries:
            time.sleep(min(8.0, 1.0 * (2 ** attempt)) * (0.5 + random.random() * 0.5))
            continue
        reason = ("http_404" if status in (404, 410) else
                  "http_429" if status == 429 else
                  "http_5xx" if status >= 500 else
                  f"http_{status}")
        record.update(status="FETCH_FAILED", failure_reason=reason)
        return None
    record.update(status="FETCH_FAILED", failure_reason=last_reason or "connection_error")
    return None


def _jina_fallback(url: str, cfg: Dict[str, Any], record: Dict[str, Any]) -> bool:
    """Last-resort text via discovery_api.jina_read (already budgeted/parked).

    Returns True when usable text was produced (record updated to PARTIAL/FULL
    by the caller's classifier).  Never raises.
    """
    if not cfg.get("use_jina", True):
        return False
    try:
        from pipeline import discovery_api
        raw, _img = discovery_api.jina_read(url, timeout=min(15.0, float(cfg["timeout"]) * 2))
        text = _strip_ui(discovery_api.jina_article_text(raw))[: int(cfg["text_cap"])]
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("[fetcher] jina fallback error: %s", type(exc).__name__)
        return False
    if not text or not _is_usable_text(text):
        return False
    record.update(method="jina", text=text, evidence_chars=len(text),
                  status="", failure_reason="", cache="miss")
    paragraphs = [p for p in re.split(r"(?<=[.!?।])\s+", text) if len(p) > 30]
    record["factual_paragraphs"] = len(paragraphs)
    record["quality"] = score_quality({"factual_paragraphs": len(paragraphs), "text": text,
                                       "dup_ratio": 0.0, "published": "", "author": ""})
    return True


_JINA_RETRYABLE = frozenset({"extraction_empty", "http_403", "http_429", "http_451", "blocked_wall"})


def acquire_story_evidence(story: Dict[str, Any], *, root: Path,
                           cfg: Optional[Dict[str, Any]] = None,
                           policy: Optional[Dict[str, Any]] = None,
                           cache: Optional[ArticleCache] = None,
                           robots: Optional[RobotsChecker] = None,
                           resolver: Optional[Callable] = None,
                           deadline: Optional[float] = None) -> Dict[str, Any]:
    """Full acquisition pipeline for one story. Never raises for network/policy
    failures — every outcome is a record with status + failure_reason."""
    cfg = cfg or default_config()
    policy = policy if policy is not None else load_domain_policy(root)
    cache = cache if cache is not None else ArticleCache(root, cfg)
    robots = robots if robots is not None else RobotsChecker(cfg, cache, resolver=resolver)
    record = _base_record(story, cfg)
    url = _clean_url(record["url"])
    record["url"] = url
    now_deadline = (deadline if deadline is not None
                    else time.monotonic() + float(cfg.get("story_deadline", 20.0)))

    if cfg.get("network_disabled"):
        record.update(status="NOT_ATTEMPTED", failure_reason="network_disabled")
        return record
    if not url:
        record.update(status="NOT_ATTEMPTED", failure_reason="invalid_url")
        return record

    # -- policy gate ------------------------------------------------------- #
    domain = _domain_of(url)
    record["domain"] = domain
    if domain in {str(d).lower() for d in (policy.get("deny") or [])}:
        record.update(status="NOT_ATTEMPTED", failure_reason="domain_denied")
        return record
    tier = record["tier"]
    if tier not in set(cfg.get("tiers") or {"1", "2"}):
        allowed = (policy.get("t3_allow") or {}).get(domain)
        if not (tier == "3" and isinstance(allowed, dict) and allowed.get("reason")):
            record.update(status="NOT_ATTEMPTED", failure_reason="tier_denied")
            return record
        record["tier_justification"] = str(allowed.get("reason"))[:200]

    # -- cache --------------------------------------------------------------- #
    cached = cache.get(url)
    if cached is not None:
        # The cache is keyed by URL, not by story: re-stamp the identity and
        # evidence baseline of the CURRENT story (two stories may share one
        # canonical URL and each needs its own patch).
        cached["story_id"] = record["story_id"]
        cached["tier"] = record["tier"]
        cached["official"] = record["official"]
        cached["rss_evidence_chars"] = record["rss_evidence_chars"]
        return cached

    if time.monotonic() > now_deadline:
        record.update(status="NOT_ATTEMPTED", failure_reason="deadline_exceeded")
        return record

    # -- SSRF pre-check (before any request; safe_get re-checks per hop) ---- #
    ok, reason = validate_url_safe(url, resolver=resolver)
    if not ok:
        record.update(status="BLOCKED_UNSAFE" if reason in ("ssrf_blocked", "redirect_to_private")
                      else "FETCH_FAILED", failure_reason=reason)
        return record

    # -- robots -------------------------------------------------------------- #
    allowed, robots_reason, crawl_delay = robots.allowed(url)
    if not allowed:
        record.update(status="ROBOTS_DENIED", failure_reason=robots_reason)
        cache.put(url, record)
        return record
    if crawl_delay > 0:
        time.sleep(min(crawl_delay, 5.0))

    # -- fetch --------------------------------------------------------------- #
    record["method"] = "direct"
    result = _attempt_direct(url, cfg, record, resolver, now_deadline)
    fetched = False
    if result is not None:
        ctype = result.content_type
        if ctype in DOCUMENT_CONTENT_TYPES:
            record.update(status="OFFICIAL_DOCUMENT", failure_reason="",
                          final_url=result.final_url, method="direct")
            cache.put(url, record)
            return record
        if ctype and ctype not in HTML_CONTENT_TYPES:
            record.update(status="FETCH_FAILED", failure_reason="wrong_content_type")
            return record  # transient-ish/unsafe: never cached
        html_text = result.body.decode(_charset_of(result) or "utf-8", "replace")
        extracted = extract_article(html_text, result.final_url or url,
                                    text_cap=int(cfg["text_cap"]))
        record.update(
            canonical_url=extracted["canonical_url"] or result.final_url or url,
            final_url=result.final_url or url,
            image_url=extracted.get("image_url") or record.get("image_url") or "",
            title=extracted["title"], published=extracted["published"],
            author=extracted["author"],
            publisher=extracted["publisher"] or record["publisher"],
            headings=extracted["headings"],
            factual_paragraphs=extracted["factual_paragraphs"],
            text=extracted["text"], evidence_chars=len(extracted["text"]),
            quality=extracted["quality"], dup_ratio=extracted["dup_ratio"],
            fetched_at=datetime.now(timezone.utc).isoformat(),
        )
        if extracted["text"]:
            record["status"] = classify_status(len(extracted["text"]), extracted["quality"], cfg)
            fetched = True
        else:
            record.update(status="EXTRACTION_FAILED", failure_reason="extraction_empty")

    # -- Jina fallback (bounded, budgeted by discovery_api) ------------------ #
    if (not fetched and record["failure_reason"] in _JINA_RETRYABLE
            and record["tier"] in {"1", "2"} and time.monotonic() < now_deadline
            and _jina_fallback(url, cfg, record)):
        record["status"] = classify_status(int(record["evidence_chars"]),
                                           float(record["quality"]), cfg)
        record["fetched_at"] = record["fetched_at"] or datetime.now(timezone.utc).isoformat()
        fetched = True

    if not fetched and record["status"] == "EXTRACTION_FAILED":
        pass  # keep extraction failure (200 OK but no usable body)
    elif not fetched and record["status"] not in ("FETCH_FAILED", "BLOCKED_UNSAFE"):
        record.update(status="FETCH_FAILED", failure_reason=record["failure_reason"] or "unknown")

    cache.put(url, record)
    return record


def _charset_of(result: FetchResult) -> str:
    try:
        from requests.utils import get_encoding_from_headers
        return get_encoding_from_headers({"Content-Type": result.content_type}) or "utf-8"
    except Exception:
        return "utf-8"


# --------------------------------------------------------------------------- #
# Batch orchestration (called by stage 10b)
# --------------------------------------------------------------------------- #

def _domain_cap(domain: str, cfg: Dict[str, Any],
                policy: Optional[Dict[str, Any]] = None) -> int:
    """Per-domain fetch cap: policy ``per_domain_max`` override, else the default.

    P7 (owner-approved D-1): ``config/domain_policy.json::per_domain_max`` may
    RAISE the cap for a single domain — e.g. ``pib.gov.in``, which became the most
    productive source in the P7 dry-run (18 of 30 resolved Google News redirects)
    once the robots.txt 403 was fixed, and was then throttled by a cap that had
    been set when PIB bodies could not be fetched at all.

    Fail-safe: a missing, malformed, fractional, boolean or non-positive override
    falls back to ``max_per_domain`` — never to unlimited, and never to 0.  The
    override only affects how many stories of a domain are *planned*; politeness
    controls (``_DomainThrottle`` concurrency, per-domain interval, robots
    crawl-delay) and the global ``max_stories`` budget are unchanged.
    """
    default_cap = int(cfg.get("max_per_domain", 8))
    overrides = (policy or {}).get("per_domain_max") or {}
    if isinstance(overrides, dict) and domain in overrides:
        raw = overrides[domain]
        if isinstance(raw, bool):
            value = None                      # True is an int subclass; still a typo
        elif isinstance(raw, int):
            value = raw
        elif isinstance(raw, float):
            value = int(raw) if float(raw).is_integer() else None   # 16.0 ok, 3.9 is a typo
        elif isinstance(raw, str):
            try:
                value = int(raw.strip())
            except ValueError:
                value = None
        else:
            value = None
        if value is None:
            logger.warning("[fetcher] per_domain_max[%s]=%r is not an integer; using default cap %d",
                           domain, raw, default_cap)
            return default_cap
        if value > 0:
            return value
        logger.warning("[fetcher] per_domain_max[%s]=%d is not positive; using default cap %d",
                       domain, value, default_cap)
    return default_cap


def _plan_fetches(roles: List[Tuple[str, Dict[str, Any]]],
                  cfg: Dict[str, Any],
                  policy: Optional[Dict[str, Any]] = None) -> Tuple[List[Tuple[str, Dict[str, Any]]],
                                                List[Tuple[str, Dict[str, Any], str]]]:
    """Priority queue over (role, story) pairs. Thin selected first, then rich
    selected, then reserves (richest RSS first, depth-capped).

    Returns (plan, skipped) where skipped carries (role, story, reason) for
    honest NOT_ATTEMPTED reporting.  Duplicate URLs stay in the plan — the
    cache/in-flight lock serves the second story without a second fetch.
    """
    plan: List[Tuple[str, Dict[str, Any]]] = []
    thin, rich = [], []
    for role, story in roles:
        if role != "selected":
            continue
        (thin if current_evidence_chars(story) < int(cfg["min_evidence"]) else rich).append((role, story))
    plan += thin + rich
    depth = int(cfg.get("reserve_depth", -1))
    res = [(r, s) for r, s in roles if r == "reserve"]
    res.sort(key=lambda rs: -current_evidence_chars(rs[1]))
    if depth >= 0:
        res = res[:depth]
    plan += res
    # Global + per-domain caps; skip stories that already carry evidence.
    out: List[Tuple[str, Dict[str, Any]]] = []
    skipped: List[Tuple[str, Dict[str, Any], str]] = []
    per_domain: Dict[str, int] = {}
    for role, story in plan:
        url = _clean_url(_story_url(story))
        if not url:
            skipped.append((role, story, "invalid_url"))
            continue
        if current_evidence_chars(story) >= int(cfg["skip_evidence_chars"]):
            skipped.append((role, story, "evidence_sufficient"))
            continue  # no pointless fetches
        domain = _domain_of(url)
        cap = _domain_cap(domain, cfg, policy)
        if per_domain.get(domain, 0) >= cap:
            skipped.append((role, story, "domain_cap"))
            continue
        if len(out) >= int(cfg["max_stories"]):
            skipped.append((role, story, "budget_exhausted"))
            continue
        per_domain[domain] = per_domain.get(domain, 0) + 1
        out.append((role, story))
    return out, skipped


class _DomainThrottle:
    def __init__(self, cfg: Dict[str, Any]):
        self.cfg = cfg
        self._sems: Dict[str, threading.Semaphore] = {}
        self._last: Dict[str, float] = {}
        self._lock = threading.Lock()

    def __call__(self, domain: str):
        with self._lock:
            sem = self._sems.get(domain)
            if sem is None:
                sem = threading.Semaphore(max(1, int(self.cfg["per_domain_concurrency"])))
                self._sems[domain] = sem
        return sem

    def wait_interval(self, domain: str) -> None:
        interval = float(self.cfg.get("domain_interval", 1.0))
        if interval <= 0:
            return
        with self._lock:
            last = self._last.get(domain, 0.0)
            now = time.monotonic()
            wait = last + interval - now
            self._last[domain] = max(now, last + interval)
        if wait > 0:
            time.sleep(min(wait, interval * 2))


def _is_gnews_link(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return (parsed.hostname or "").endswith("news.google.com") and "/articles/" in parsed.path


def _resolve_gnews_links(roles: List[Tuple[str, Dict[str, Any]]], cfg: Dict[str, Any],
                         cache: ArticleCache, resolver: Optional[Callable],
                         stats: Optional[Dict[str, Any]] = None) -> List[Tuple[str, Dict[str, Any]]]:
    """Replace news.google.com redirect links with their publisher URLs.

    Reuses the EXACT resolver the image pipeline already runs in production
    (news_images.resolve_google_news): URL decoding against a fixed public
    host — not article-content fetching.  The resolved publisher URL then
    goes through the full SSRF validation here and the full robots/tier/
    rate-limit policy at fetch time, exactly like any other URL.  Resolutions
    are bounded (gnews_resolve_max), cached (24 h) for repair-cycle reuse and
    run in parallel; unsafe or failed resolutions keep the original link (the
    fetch then records the honest robots/HTTP outcome).
    """
    todo = [(role, story, _clean_url(_story_url(story))) for role, story in roles]
    gnews = [(role, story, url) for role, story, url in todo if _is_gnews_link(url)]
    if stats is not None:
        stats.update(gnews_links=len(gnews), gnews_unique=len({u for _, _, u in gnews}),
                     gnews_budget=0, gnews_resolved=0, gnews_unresolved=0,
                     gnews_cached_resolutions=0, gnews_by_domain={},
                     gnews_resolved_map={})
    if not gnews:
        return roles
    budget = max(0, int(cfg.get("gnews_resolve_max", 40)))
    to_resolve = gnews[:budget]
    unique_urls = list(dict.fromkeys(url for _, _, url in to_resolve))
    # P7 (Part 3): Google News contribution is measured separately from the
    # sanctioned official feeds.  These counters feed metrics["gnews_*"] so a
    # dry-run report can state how much evidence came from redirect resolution
    # rather than from a publisher feed.  Resolution never bypasses anything: the
    # destination URL still goes through SSRF validation, robots.txt, tier policy
    # and rate limiting exactly like any other URL.
    _stats_lock = threading.Lock()
    _cached_hits = [0]

    def _resolve_one(url: str) -> str:
        key = "gnews::" + hashlib.sha1(url.encode("utf-8")).hexdigest()
        entry = cache.get_raw(key)
        if entry is not None:
            with _stats_lock:
                _cached_hits[0] += 1
            return str(entry.get("resolved") or "")
        real = ""
        try:
            from pipeline import news_images
            real = (news_images.resolve_google_news(
                url, news_images._default_fetch, news_images._default_post,
                timeout=float(cfg["timeout"])) or "").strip()
        except Exception as exc:  # resolver is best-effort, never fatal
            logger.info("[fetcher] google-news resolution failed for %s: %s", url[:80],
                        type(exc).__name__)
        if real:
            ok, _reason = validate_url_safe(real, resolver=resolver)
            if not ok:
                logger.warning("[fetcher] google-news resolution produced an unsafe URL; discarded")
                real = ""
            else:
                cache.put_raw(key, {"resolved": real, "original": url},
                              ttl_h=float(cfg.get("cache_ttl_h", 24.0)))
        return real

    resolved: Dict[str, str] = {}
    workers = max(1, int(cfg["concurrency"]))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="alp-gnews") as pool:
        for url, real in zip(unique_urls, pool.map(_resolve_one, unique_urls)):
            resolved[url] = real

    out: List[Tuple[str, Dict[str, Any]]] = []
    resolved_count = 0
    unresolved_count = 0
    budget_skipped = 0
    by_domain: Dict[str, int] = {}
    resolved_map: Dict[str, str] = {}
    in_budget = {url for _, _, url in to_resolve}
    for role, story, url in todo:
        if not _is_gnews_link(url):
            out.append((role, story))
            continue
        real = resolved.get(url, "")
        if url not in in_budget:
            budget_skipped += 1
        if real:
            patched_story = dict(story)
            patched_story["link"] = real
            patched_story["original_link"] = url
            out.append((role, patched_story))
            resolved_count += 1
            resolved_map[url] = real
            dom = _domain_of(real)
            by_domain[dom] = by_domain.get(dom, 0) + 1
        else:
            unresolved_count += 1
            out.append((role, story))  # honest outcome via robots/HTTP at fetch time
    logger.info("[fetcher] google-news links: %d resolved to publisher URLs (%d attempted, budget %d)",
                resolved_count, len(to_resolve), budget)
    if stats is not None:
        stats.update(gnews_budget=budget, gnews_resolved=resolved_count,
                     gnews_unresolved=unresolved_count, gnews_budget_skipped=budget_skipped,
                     gnews_cached_resolutions=_cached_hits[0], gnews_by_domain=by_domain,
                     gnews_resolved_map=resolved_map)
    return out


def fetch_selected_evidence(items: List[Dict[str, Any]], reserves: List[Dict[str, Any]],
                            root: Path, cfg: Optional[Dict[str, Any]] = None,
                            policy: Optional[Dict[str, Any]] = None,
                            resolver: Optional[Callable] = None) -> Dict[str, Any]:
    """Acquire evidence for selected stories + reserves.

    Returns {"records": [...], "metrics": {...}, "patches": {story_id: {...}}}
    where patches carry the fields to merge into the selected-file items
    (raw_facts + article_evidence).  Never raises for per-story failures.
    """
    started = time.monotonic()
    cfg = {**default_config(), **(cfg or {})}
    root = Path(root)
    policy = policy if policy is not None else load_domain_policy(root)
    cache = ArticleCache(root, cfg)
    cache.evict_if_needed()
    robots = RobotsChecker(cfg, cache, resolver=resolver)
    throttle = _DomainThrottle(cfg)
    global_deadline = started + float(cfg["global_deadline"])

    discovered = len(items) + len(reserves)
    roles: List[Tuple[str, Dict[str, Any]]] = ([("selected", s) for s in items]
                                               + [("reserve", r) for r in reserves])
    gnews_stats: Dict[str, Any] = {}
    if cfg.get("gnews_resolve", True) and not cfg.get("network_disabled"):
        roles = _resolve_gnews_links(roles, cfg, cache, resolver, stats=gnews_stats)
    plan, skipped = _plan_fetches(roles, cfg, policy)
    records: List[Dict[str, Any]] = []
    budget_exhausted = False

    # Stories skipped by planning still get lightweight records for reporting.
    for role, story, reason in skipped:
        record = _base_record(story, cfg)
        record["url"] = _clean_url(record["url"])
        record["role"] = role
        record.update(status="NOT_ATTEMPTED", failure_reason=reason)
        record["disposition"] = disposition_of(record)
        if reason == "budget_exhausted":
            budget_exhausted = True
        records.append(record)

    # P7 (Part 7): URLs whose bytes were actually requested during THIS run, so a
    # second story sharing the same canonical URL is reported as `duplicate_url`
    # (served by the in-flight lock + cache) instead of masquerading as a second
    # fetch attempt.
    fetched_this_run: Dict[str, str] = {}
    fetched_guard = threading.Lock()

    # In-flight lock per canonical URL: two stories sharing one URL never
    # trigger two fetches — the second waits and is served from the cache.
    url_locks: Dict[str, threading.Lock] = {}
    url_locks_guard = threading.Lock()

    def _url_lock(url: str) -> threading.Lock:
        with url_locks_guard:
            lock = url_locks.get(url)
            if lock is None:
                lock = threading.Lock()
                url_locks[url] = lock
            return lock

    def _work(role: str, story: Dict[str, Any]) -> Dict[str, Any]:
        url = _clean_url(_story_url(story))
        domain = _domain_of(url)
        if time.monotonic() > global_deadline:
            record = _base_record(story, cfg)
            record.update(url=url, status="NOT_ATTEMPTED", failure_reason="deadline_exceeded")
            record["disposition"] = disposition_of(record)
            return record
        with _url_lock(url):
            with fetched_guard:
                first_for_url = fetched_this_run.get(url, "")
            with throttle(domain):
                throttle.wait_interval(domain)
                record = acquire_story_evidence(
                    story, root=root, cfg=cfg, policy=policy, cache=cache,
                    robots=robots, resolver=resolver,
                    deadline=min(time.monotonic() + float(cfg["story_deadline"]), global_deadline),
                )
            with fetched_guard:
                cache_hit = str(record.get("cache") or "").lower() == "hit"
                if cache_hit and first_for_url:
                    record["duplicate_of"] = first_for_url      # in-flight duplicate
                elif not cache_hit and url:
                    fetched_this_run.setdefault(url, str(record.get("story_id") or ""))
        # A cache-served record still carries the disposition stamped by the run
        # that populated it.  Recompute so every counter describes THIS run.
        record.pop("disposition", None)
        record["role"] = role
        record["disposition"] = disposition_of(record)
        return record

    workers = max(1, int(cfg["concurrency"]))
    if plan:
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="alp-fetch") as pool:
            futures = {pool.submit(_work, role, story): story for role, story in plan}
            for future in as_completed(futures):
                try:
                    records.append(future.result())
                except Exception as exc:  # internal bug — record honestly
                    story = futures[future]
                    record = _base_record(story, cfg)
                    record.update(status="FETCH_FAILED",
                                  failure_reason=f"internal_error:{type(exc).__name__}")
                    record["disposition"] = disposition_of(record)
                    records.append(record)

    metrics = build_metrics(records, cache, discovered, len(plan), budget_exhausted,
                            int((time.monotonic() - started) * 1000), gnews_stats)
    patches = build_patches(records, cfg)
    return {"records": records, "metrics": metrics, "patches": patches}


def build_patches(records: List[Dict[str, Any]], cfg: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """story_id → fields to merge into the selected item (only improvements)."""
    patches: Dict[str, Dict[str, Any]] = {}
    for record in records:
        text = str(record.get("text") or "")
        status = str(record.get("status") or "")
        if status not in ("FULL_ARTICLE", "PARTIAL_ARTICLE", "OFFICIAL_DOCUMENT") or not text:
            continue
        if len(text) <= int(record.get("rss_evidence_chars") or 0):
            continue  # fetched body is not better than RSS evidence — keep RSS
        patches[str(record.get("story_id"))] = {
            "raw_facts": text[: int(cfg["text_cap"])],
            "article_evidence": {
                "status": status,
                "evidence_chars": int(record.get("evidence_chars") or len(text)),
                "quality": float(record.get("quality") or 0.0),
                "method": record.get("method") or "direct",
                "fetched_at": record.get("fetched_at") or "",
                "source_url": record.get("final_url") or record.get("url") or "",
                "image_url": record.get("image_url") or "",
                "publisher": record.get("publisher") or "",
                "published": record.get("published") or "",
            },
        }
    return patches


# --------------------------------------------------------------------------- #
# P7 (Part 7): fetch-counter accounting
# --------------------------------------------------------------------------- #
#
# P6 reported "56 discovered → 40 selected → 15 attempted" and the three numbers
# could not be reconciled, because (a) `attempted` was derived from the `method`
# field, which a CACHE-SERVED record inherits from the run that originally
# fetched it, and (b) the reasons a story never reached an HTTP request were
# spread across `status` and `failure_reason` with no single exhaustive mapping.
# A ROBOTS_DENIED record could therefore be counted twice (once as attempted via
# its stale method, once as robots_denied), while tier/domain/budget/deadline
# denials were only visible as an aggregate NOT_ATTEMPTED count.
#
# Every record now carries exactly ONE `disposition`, assigned by
# `disposition_of()` below.  The dispositions are mutually exclusive and
# exhaustive over the records list, so `sum(dispositions.values()) == len(records)
# == discovered` is asserted in the metrics block (`reconciliation.balanced`).
# Diagnostics (status, failure_reason, http_status, top_failure_domains) remain
# separate fields and are never folded into the counters.
DISPOSITION_ORDER = (
    "attempted",            # an HTTP request was actually issued for this record
    "already_cached",       # served from the positive/negative cache, no request
    "duplicate_url",        # same canonical URL fetched for another story this run
    "robots_denied",        # robots.txt (or RFC 9309 fail-safe on 401/403) denied
    "blocked_unsafe",       # SSRF / private-address / redirect-target block
    "failed_before_request",# FETCH_FAILED without any request being sent
    "tier_denied",          # source tier outside FETCH_TIERS and no t3 allowance
    "domain_denied",        # domain in domain_policy deny list
    "domain_cap",           # per-domain MAX_PER_DOMAIN reached
    "budget_not_reached",   # global MAX_STORIES budget exhausted before this story
    "deadline_not_reached", # local/global fetch deadline passed before this story
    "evidence_sufficient",  # story already carries SKIP_EVIDENCE_CHARS of evidence
    "invalid_url",          # no usable URL on the story
    "network_disabled",     # dry-run/offline mode
)

# planning-skip reasons (_plan_fetches) and in-flight denial reasons
# (acquire_story_evidence) that are reported without any HTTP request.
_REASON_DISPOSITION = {
    "invalid_url": "invalid_url",
    "evidence_sufficient": "evidence_sufficient",
    "domain_cap": "domain_cap",
    "budget_exhausted": "budget_not_reached",
    "tier_denied": "tier_denied",
    "domain_denied": "domain_denied",
    "deadline_exceeded": "deadline_not_reached",
    "network_disabled": "network_disabled",
}


def disposition_of(record: Dict[str, Any]) -> str:
    """Return the single mutually-exclusive disposition of one fetch record.

    Pure function of the record; safe to call twice (idempotent).  Anything not
    covered by the known table is reported as ``other:<reason>`` rather than
    being silently dropped, so the counters always sum to the record count.
    """
    status = str(record.get("status") or "")
    reason = str(record.get("failure_reason") or "")
    method = str(record.get("method") or "")
    if str(record.get("duplicate_of") or ""):
        return "duplicate_url"
    if str(record.get("cache") or "").lower() == "hit":
        return "already_cached"
    if status == "ROBOTS_DENIED":
        return "robots_denied"
    if status == "BLOCKED_UNSAFE":
        return "blocked_unsafe"
    if method in ("direct", "jina"):
        return "attempted"
    mapped = _REASON_DISPOSITION.get(reason)
    if mapped:
        return mapped
    if reason.startswith("internal_error"):
        # An exception inside our own worker: whether a request had already been
        # sent is unknown, so this is reported as its own explicit bucket rather
        # than being folded into failed_before_request.
        return "other:internal_error"
    if status == "FETCH_FAILED":
        # SSRF pre-check rejection: no request was sent.
        return "failed_before_request"
    return "other:" + (reason or status or "unknown")


def build_metrics(records: List[Dict[str, Any]], cache: ArticleCache, discovered: int,
                  selected_for_fetch: int, budget_exhausted: bool, elapsed_ms: int,
                  gnews: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    def count(**match) -> int:
        total = 0
        for record in records:
            if all(str(record.get(k) or "") == v for k, v in match.items()):
                total += 1
        return total

    # P7 (Part 7): one disposition per record, mutually exclusive + exhaustive.
    for record in records:
        if not record.get("disposition"):
            record["disposition"] = disposition_of(record)
    dispositions: Dict[str, int] = {}
    for record in records:
        key = str(record.get("disposition") or "other:unknown")
        dispositions[key] = dispositions.get(key, 0) + 1
    ordered = {name: dispositions[name] for name in DISPOSITION_ORDER if name in dispositions}
    ordered.update({k: v for k, v in sorted(dispositions.items()) if k not in ordered})
    http_attempts = dispositions.get("attempted", 0)
    without_request = len(records) - http_attempts
    disposition_sum = sum(dispositions.values())
    reconciliation = {
        "discovered": discovered,
        "records": len(records),
        "planned": selected_for_fetch,
        "not_planned": len(records) - selected_for_fetch,
        "http_attempts_this_run": http_attempts,
        "resolved_without_request": without_request,
        "disposition_sum": disposition_sum,
        # Both equalities must hold; if they ever do not, a disposition is being
        # double-counted or a record is escaping the mapping, and the report must
        # say so instead of presenting inconsistent counters.
        "records_equal_discovered": len(records) == discovered,
        "dispositions_sum_to_records": disposition_sum == len(records),
        "balanced": len(records) == discovered and disposition_sum == len(records),
    }

    # P7 (Part 3): Google News redirect contribution, measured separately from
    # the sanctioned official feeds so a dry-run report can state how much
    # evidence came from redirect resolution.
    gnews_metrics: Dict[str, Any] = {
        "links_seen": int((gnews or {}).get("gnews_links") or 0),
        "unique_links": int((gnews or {}).get("gnews_unique") or 0),
        "resolve_budget": int((gnews or {}).get("gnews_budget") or 0),
        "resolved": int((gnews or {}).get("gnews_resolved") or 0),
        "unresolved": int((gnews or {}).get("gnews_unresolved") or 0),
        "skipped_over_budget": int((gnews or {}).get("gnews_budget_skipped") or 0),
        "cached_resolutions": int((gnews or {}).get("gnews_cached_resolutions") or 0),
        "resolved_domains": dict((gnews or {}).get("gnews_by_domain") or {}),
    }
    gnews_records = [r for r in records if _is_gnews_link(str(r.get("original_url") or ""))]
    gnews_disp: Dict[str, int] = {}
    for record in gnews_records:
        key = str(record.get("disposition") or "other:unknown")
        gnews_disp[key] = gnews_disp.get(key, 0) + 1
    gnews_metrics.update(
        records=len(gnews_records),
        dispositions=dict(sorted(gnews_disp.items())),
        evidence_success=sum(1 for r in gnews_records
                             if str(r.get("status")) in ("FULL_ARTICLE", "PARTIAL_ARTICLE")),
        evidence_chars=sum(int(r.get("evidence_chars") or 0) for r in gnews_records
                           if str(r.get("status")) in ("FULL_ARTICLE", "PARTIAL_ARTICLE")),
    )

    chars = [int(r.get("evidence_chars") or 0) for r in records
             if str(r.get("status")) in ("FULL_ARTICLE", "PARTIAL_ARTICLE")]
    chars_sorted = sorted(chars)
    median = (chars_sorted[len(chars_sorted) // 2] if chars_sorted else 0)
    failure_domains: Dict[str, Dict[str, Any]] = {}
    for record in records:
        if record.get("status") in ("FETCH_FAILED", "EXTRACTION_FAILED", "ROBOTS_DENIED",
                                    "BLOCKED_UNSAFE"):
            dom = str(record.get("domain") or _domain_of(str(record.get("url") or "")))
            entry = failure_domains.setdefault(dom, {"domain": dom, "count": 0,
                                                     "reasons": {}})
            entry["count"] += 1
            reason = str(record.get("failure_reason") or record.get("status"))
            entry["reasons"][reason] = entry["reasons"].get(reason, 0) + 1
    top_failures = sorted(failure_domains.values(), key=lambda d: -d["count"])[:8]
    for entry in top_failures:
        top = sorted(entry["reasons"].items(), key=lambda kv: -kv[1])
        entry["top_reason"] = top[0][0] if top else ""
        del entry["reasons"]
    return {
        "discovered": discovered,
        "selected_for_fetch": selected_for_fetch,
        # P7: `attempted` now means "an HTTP request was issued for this record
        # during THIS run".  The P6 definition (method in direct/jina/cache)
        # counted cache-served records as attempts, because a cached record
        # inherits the method of the run that originally fetched it — that is how
        # 40 selected stories could be reported alongside 15 attempts with no way
        # to account for the other 25.  Status counters below are unchanged.
        "attempted": http_attempts,
        "resolved_without_request": without_request,
        "already_cached": dispositions.get("already_cached", 0),
        "duplicate_url": dispositions.get("duplicate_url", 0),
        "dispositions": ordered,
        "reconciliation": reconciliation,
        "gnews": gnews_metrics,
        "success": count(status="FULL_ARTICLE") + count(status="PARTIAL_ARTICLE"),
        "full_article": count(status="FULL_ARTICLE"),
        "partial_article": count(status="PARTIAL_ARTICLE"),
        "extraction_failed": count(status="EXTRACTION_FAILED"),
        "fetch_failed": count(status="FETCH_FAILED"),
        "robots_denied": count(status="ROBOTS_DENIED"),
        "blocked_unsafe": count(status="BLOCKED_UNSAFE"),
        "official_document": count(status="OFFICIAL_DOCUMENT"),
        "rss_only": count(status="RSS_ONLY"),
        "not_attempted": count(status="NOT_ATTEMPTED"),
        "cache_hits": cache.hits,
        "cache_misses": cache.misses,
        "cache_saves": cache.saves,
        "avg_evidence_chars": round(sum(chars) / len(chars), 1) if chars else 0,
        "median_evidence_chars": median,
        "recovered_reserves": sum(1 for r in records
                                  if r.get("role") == "reserve"
                                  and r.get("status") in ("FULL_ARTICLE", "PARTIAL_ARTICLE")),
        "top_failure_domains": top_failures,
        "budget_exhausted": budget_exhausted,
        "elapsed_ms": elapsed_ms,
    }
