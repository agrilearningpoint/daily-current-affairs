"""Canonical source registry for the daily current-affairs pipeline.

Single source of truth for every RSS source consumed by collection stages.

Design rules (Task 01):
- Reuses existing Python registries (config.feeds.VERIFIED_RSS and
  config.sources.ALL_SOURCES). No URL is duplicated here.
- No ``sources.json`` compatibility shim: if a JSON file ever appears it is
  ignored on purpose so two divergent lists can never coexist silently.
- Fail-loud: malformed or empty configuration raises SourceConfigError with an
  actionable message instead of producing an empty edition.
- No circular imports: this module imports only stdlib + config modules;
  nothing inside config/ imports this module.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

logger = logging.getLogger("source_registry")

_URL_RE = re.compile(r"^https?://", re.IGNORECASE)
_QUALITY_SCHEMA_VERSION = 1
_QUALITY_FILE = Path(__file__).resolve().parent.parent / "config" / "source_quality.json"


class SourceConfigError(RuntimeError):
    """Raised when the canonical source configuration is unusable."""


@dataclass(frozen=True)
class SourceSpec:
    """One validated RSS source entry."""

    source_id: str
    name: str
    rss_url: str
    tier: int = 2
    category: str = "general"
    official: bool = False
    language: str = "en"
    enabled: bool = True
    verification_policy: str = "corroborate"
    extra: dict = field(default_factory=dict)
    # --- P7 Part 2: advisory source-quality scores (config/source_quality.json) ---
    # These three fields are DIAGNOSTIC AND ORDERING HINTS ONLY.  They are
    # deliberately split so that source authority can never be mistaken for
    # content evidence:
    #   quality_authority  – who is speaking (registry level; not an HTTP fact)
    #   quality_score      – composite operational score (feed works? dates? body?)
    #   evidence_profile   – what the pipeline measured it can actually obtain
    # No gate in agents/04, agents/10b, agents/19 or pipeline/article_fetcher
    # reads them.  Evidence thresholds (MIN_EVIDENCE 260 / PARTIAL 400 /
    # FULL 1200 / MIN_QUALITY 0.35) are unchanged by a 1.0 score here.
    quality_authority: float = 0.0
    quality_score: float = 0.0
    evidence_profile: str = "unverified"
    quality: dict = field(default_factory=dict)


def _valid_http_url(url: object) -> bool:
    return isinstance(url, str) and bool(_URL_RE.match(url.strip()))


def _domain_of(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def load_source_quality(path: Optional[Path] = None) -> Dict[str, Any]:
    """Load the P7 source-quality registry (advisory, fail-soft).

    Returns ``{"schema_version": int, "by_domain": {domain: record},
    "by_feed_url": {url: record}, "error": str}``.

    Fail-soft on purpose: this file carries measured *scores*, not source
    definitions.  A missing, malformed or future-version file must never stop an
    edition (that would turn an advisory diagnostic into a single point of
    failure), so problems are logged and reported in ``error`` while the
    pipeline continues with neutral scores.  Source definitions stay fail-loud
    in _load_verified_rss / _load_all_sources.
    """
    out: Dict[str, Any] = {"schema_version": 0, "by_domain": {}, "by_feed_url": {},
                           "error": "", "generated_at": "", "count": 0}
    target = Path(path) if path else _QUALITY_FILE
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
        logger.warning("[registry] source-quality file unusable (%s); continuing with "
                       "neutral scores", out["error"])
        return out
    version = raw.get("schema_version")
    if version != _QUALITY_SCHEMA_VERSION:
        out["error"] = (f"schema_version {version!r} != expected "
                        f"{_QUALITY_SCHEMA_VERSION}; ignoring file")
        logger.warning("[registry] %s", out["error"])
        return out
    out["schema_version"] = int(version)
    out["generated_at"] = str(raw.get("generated_at") or "")
    for entry in raw.get("sources") or []:
        if not isinstance(entry, dict):
            continue
        domain = _domain_of(str(entry.get("feed_url") or "")) or str(entry.get("domain") or "")
        if not domain or domain in ("unreachable_from_sandbox", "no_feed_advertisement_anywhere"):
            continue  # aggregate diagnostic rows, not per-source scores
        record = {
            "domain": domain,
            "name": str(entry.get("name") or ""),
            "feed_url": str(entry.get("feed_url") or ""),
            "verified_at": str(entry.get("verified_at") or ""),
            "authority": float((entry.get("dimensions") or {}).get("official_authority") or 0.0),
            "score": float(entry.get("source_score") or 0.0),
            "evidence_profile": str(entry.get("evidence_profile") or "unverified"),
            "language": str(entry.get("language") or "en"),
            "dimensions": dict(entry.get("dimensions") or {}),
            "measured": dict(entry.get("measured") or {}),
            "action": str(entry.get("action") or ""),
            "notes": str(entry.get("notes") or ""),
        }
        out["by_domain"].setdefault(domain, record)
        if record["feed_url"]:
            out["by_feed_url"][record["feed_url"]] = record
    out["count"] = len(out["by_domain"])
    return out


def attach_source_quality(specs: List[SourceSpec],
                          quality: Optional[Dict[str, Any]] = None) -> List[SourceSpec]:
    """Return specs with advisory quality fields filled from the P7 registry.

    Match order: exact feed URL first, then domain.  Unmatched sources keep
    neutral values (score 0.0, profile "unverified") — an unmeasured source is
    never assumed good or bad.
    """
    from dataclasses import replace

    q = quality if quality is not None else load_source_quality()
    by_url = q.get("by_feed_url") or {}
    by_domain = q.get("by_domain") or {}
    out: List[SourceSpec] = []
    for spec in specs:
        rec = by_url.get(spec.rss_url) or by_domain.get(_domain_of(spec.rss_url))
        if not rec:
            out.append(spec)
            continue
        out.append(replace(
            spec,
            quality_authority=float(rec.get("authority") or 0.0),
            quality_score=float(rec.get("score") or 0.0),
            evidence_profile=str(rec.get("evidence_profile") or "unverified"),
            quality={k: v for k, v in rec.items() if k not in ("dimensions", "measured")},
        ))
    return out


def _load_verified_rss() -> List[SourceSpec]:
    """Load VERIFIED_RSS from config/feeds.py (primary curated list)."""
    try:
        from config.feeds import VERIFIED_RSS
    except ImportError as exc:  # pragma: no cover - packaging issue
        raise SourceConfigError(
            f"Cannot import config.feeds.VERIFIED_RSS: {exc}"
        ) from exc

    if not isinstance(VERIFIED_RSS, list) or not VERIFIED_RSS:
        raise SourceConfigError(
            "config.feeds.VERIFIED_RSS is missing or empty; refusing to run "
            "collection with zero sources."
        )

    specs: List[SourceSpec] = []
    problems: List[str] = []
    for idx, entry in enumerate(VERIFIED_RSS):
        where = f"VERIFIED_RSS[{idx}]"
        if isinstance(entry, (tuple, list)) and len(entry) == 4:
            name, rss, tier, category = entry
            entry = {"name": name, "rss": rss, "tier": tier, "category": category}
        if not isinstance(entry, dict):
            problems.append(f"{where}: expected dict or four-field tuple, got {type(entry).__name__}")
            continue
        name = str(entry.get("name") or "").strip()
        rss = str(entry.get("rss") or "").strip()
        if not name:
            problems.append(f"{where}: missing 'name'")
            continue
        if not _valid_http_url(rss):
            problems.append(f"{where} ({name}): invalid or missing 'rss' URL: {rss!r}")
            continue
        try:
            tier = int(str(entry.get("tier", 2)).removeprefix("tier"))
            if tier not in {1, 2, 3}:
                raise ValueError("tier outside 1..3")
        except (ValueError, TypeError):
            problems.append(f"{where}: invalid tier {entry.get('tier')!r}")
            continue
        specs.append(
            SourceSpec(
                source_id=f"feed-{idx:02d}-{re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')}",
                name=name,
                rss_url=rss.strip(),
                tier=tier,
                category=str(entry.get("category", "general")),
                official=bool(entry.get("official", tier == 1)),
                language=str(entry.get("language", "en")),
                enabled=bool(entry.get("enabled", True)),
                verification_policy=str(entry.get("verification_policy", "corroborate")),
                extra={k: v for k, v in entry.items()
                       if k not in {"name", "rss", "tier", "category", "official",
                                    "language", "enabled", "verification_policy"}},
            )
        )
    if problems:
        raise SourceConfigError(
            "Malformed source configuration in config.feeds.VERIFIED_RSS:\n  - "
            + "\n  - ".join(problems)
        )
    if not specs:
        raise SourceConfigError(
            "config.feeds.VERIFIED_RSS contained no usable entries."
        )
    return specs


def _load_all_sources(specs: List[SourceSpec]) -> None:
    """Merge ALL_SOURCES from config/sources.py into the registry in place.

    Entries already present (matched by RSS URL) are skipped so the same feed
    is never fetched twice. Sources without an ``rss`` key are skipped with a
    note — they cannot be fetched by an RSS collector and must not be
    silently counted as live sources.
    """
    try:
        from config.sources import ALL_SOURCES
    except ImportError as exc:  # pragma: no cover - packaging issue
        raise SourceConfigError(
            f"Cannot import config.sources.ALL_SOURCES: {exc}"
        ) from exc

    if not isinstance(ALL_SOURCES, (list, tuple)):
        raise SourceConfigError(
            "config.sources.ALL_SOURCES must be a list of source dicts; "
            f"got {type(ALL_SOURCES).__name__}."
        )

    seen_urls = {s.rss_url for s in specs}
    problems: List[str] = []
    for idx, entry in enumerate(ALL_SOURCES):
        where = f"ALL_SOURCES[{idx}]"
        if not isinstance(entry, dict):
            problems.append(f"{where}: expected dict, got {type(entry).__name__}")
            continue
        name = str(entry.get("name") or entry.get("id") or "").strip()
        rss = str(entry.get("rss") or "").strip()
        if not rss:
            continue  # non-RSS source definition; out of scope for RSS collector
        if not _valid_http_url(rss):
            problems.append(f"{where} ({name}): invalid 'rss' URL: {rss!r}")
            continue
        if rss in seen_urls:
            continue  # already covered by VERIFIED_RSS — do not duplicate fetches
        seen_urls.add(rss)
        level = entry.get("level")
        inferred = 1 if isinstance(level, int) and level <= 3 else 2 if level == 4 else 3
        tier_raw = entry.get("tier", inferred)
        try:
            tier = int(str(tier_raw).removeprefix("tier"))
            if tier not in {1, 2, 3}:
                raise ValueError("invalid tier")
        except (TypeError, ValueError):
            problems.append(f"{where}: invalid tier {tier_raw!r}")
            continue
        publisher_host = urlparse(entry.get("url", "")).hostname
        feed_host = urlparse(rss).hostname
        direct = bool(publisher_host and feed_host and (feed_host == publisher_host or feed_host.endswith("." + publisher_host)))
        specs.append(
            SourceSpec(
                source_id=str(entry.get("id") or f"src-{idx:02d}"),
                name=name or str(entry.get("id") or f"src-{idx:02d}"),
                rss_url=rss,
                tier=tier,
                category=str(entry.get("category", "general")),
                official=bool(entry.get("official", tier == 1 and direct)),
                language=str(entry.get("language", "en")),
                enabled=bool(entry.get("enabled", True)),
                verification_policy=str(entry.get("verification_policy", "corroborate")),
                extra={k: v for k, v in entry.items()
                       if k not in {"id", "name", "rss", "tier", "category", "official",
                                    "language", "enabled", "verification_policy"}},
            )
        )
    if problems:
        raise SourceConfigError(
            "Malformed source configuration in config.sources.ALL_SOURCES:\n  - "
            + "\n  - ".join(problems)
        )


def load_sources(attach_quality: bool = True) -> List[SourceSpec]:
    """Return the validated canonical list of enabled RSS sources.

    Raises:
        SourceConfigError: if either registry is missing, empty or malformed.

    ``attach_quality`` adds the advisory P7 source-quality fields
    (quality_authority / quality_score / evidence_profile).  It never changes
    WHICH sources are returned and never changes their ORDER — collection order
    stays exactly as the registries declare it, so scoring cannot silently
    reshuffle an edition.
    """
    specs = _load_verified_rss()
    _load_all_sources(specs)
    enabled = [s for s in specs if s.enabled]
    if not enabled:
        raise SourceConfigError(
            "All configured sources are disabled; refusing to run collection."
        )
    if attach_quality:
        enabled = attach_source_quality(enabled)
    return enabled


def registry_summary() -> dict:
    """Small introspection payload used by logs/tests (no network access)."""
    specs = load_sources()
    tiers: dict = {}
    categories: dict = {}
    for s in specs:
        tiers[s.tier] = tiers.get(s.tier, 0) + 1
        categories[s.category] = categories.get(s.category, 0) + 1
    quality = load_source_quality()
    profiles: dict = {}
    for s in specs:
        profiles[s.evidence_profile] = profiles.get(s.evidence_profile, 0) + 1
    dead = sorted(s.name for s in specs if s.evidence_profile == "feed_dead")
    return {
        "count": len(specs),
        "by_tier": tiers,
        "by_category": categories,
        "source_ids": sorted(s.source_id for s in specs),
        # P7 Part 2 observability: how many declared feeds are actually usable,
        # measured rather than assumed.
        "quality_scored": sum(1 for s in specs if s.quality_score > 0.0),
        "by_evidence_profile": profiles,
        "feeds_measured_dead": dead,
        "quality_registry_error": quality.get("error") or "",
        "quality_registry_generated_at": quality.get("generated_at") or "",
    }
