#!/usr/bin/env python3
"""Offline Historical Recall, Precision, and URL-Provenance Benchmark.

Evaluates the production headline/noise/exam-relevance filters against the
historical raw collection fixture `tests/fixtures/raw_2026-11-02_subset.json`
(16 real articles from run 41437192142) without making any live network calls
or fabricating live RSS metrics.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline.exam_relevance import drop_reason, exam_score  # noqa: E402
from pipeline.news_filters import is_non_news, is_opinion, is_truncated  # noqa: E402

_sf_spec = importlib.util.spec_from_file_location("source_fetch", ROOT / "pipeline" / "01_source_fetch.py")
_sf_mod = importlib.util.module_from_spec(_sf_spec)
_sf_spec.loader.exec_module(_sf_mod)
clean_and_validate_headline = _sf_mod.clean_and_validate_headline
clean_url = _sf_mod.clean_url

# Ground-truth exam-relevance annotations for the 16 real articles in raw_2026-11-02_subset.json
EXPECTED_RELEVANT_SUBSTRINGS = (
    "Corvettes for Indian Navy",
    "ASHUTOSH DIXIT",
    "Pune Metro Projects",
    "GSLV-F18/NVS-03",
    "RoDTEP",
    "second cyclone in a week",
    "VB-G RAM G Act",
    "India factory growth slows",
    "Visit of Foreign Secretary to Nepal",
    "Official visit of Foreign Secretary to UAE",
    "GST collections in the country surge",
)


def _is_expected_relevant(title: str) -> bool:
    return any(tok in title for tok in EXPECTED_RELEVANT_SUBSTRINGS)


def evaluate_fixture(fixture_path: Path | None = None) -> Dict[str, Any]:
    path = fixture_path or (ROOT / "tests" / "fixtures" / "raw_2026-11-02_subset.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    articles: List[Dict[str, Any]] = list(data.get("articles") or [])

    tp = fp = fn = tn = 0
    gnews_redirect_count = 0
    direct_url_count = 0
    cleaned_url_preserved = 0
    rows = []

    for art in articles:
        raw_title = str(art.get("title") or "")
        link = str(art.get("link") or "")
        cleaned_link = clean_url(link)
        if "news.google.com" in cleaned_link:
            gnews_redirect_count += 1
        else:
            direct_url_count += 1
        if cleaned_link.startswith(("http://", "https://")):
            cleaned_url_preserved += 1

        cleaned_title, valid_hl = clean_and_validate_headline(raw_title, str(art.get("source_name") or ""))
        item_probe = {
            "title": cleaned_title or raw_title,
            "summary": str(art.get("summary") or ""),
            "source_name": str(art.get("source_name") or ""),
            "category": str(art.get("category") or ""),
            "link": cleaned_link,
        }
        dr = drop_reason(item_probe)
        non_news = is_non_news(item_probe["title"])
        opinion = is_opinion(item_probe)
        trunc = is_truncated(item_probe["title"])
        score = exam_score(item_probe)

        predicted = bool(valid_hl and not dr and not non_news and not opinion and not trunc)
        expected = _is_expected_relevant(raw_title)

        if predicted and expected:
            tp += 1
        elif predicted and not expected:
            fp += 1
        elif not predicted and expected:
            fn += 1
        else:
            tn += 1

        rows.append({
            "title": raw_title[:75],
            "expected": expected,
            "predicted": predicted,
            "drop_reason": dr or ("non_news" if non_news else ("opinion" if opinion else ("invalid_hl" if not valid_hl else ""))),
            "exam_score": round(float(score), 2),
            "is_gnews_redirect": "news.google.com" in cleaned_link,
        })

    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    return {
        "benchmark_scope": "offline_historical_fixture",
        "fixture": str(path.relative_to(ROOT)),
        "total_articles": len(articles),
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "direct_url_count": direct_url_count,
        "gnews_redirect_count": gnews_redirect_count,
        "direct_url_rate": round(direct_url_count / max(1, len(articles)), 4),
        "rows": rows,
    }


if __name__ == "__main__":
    res = evaluate_fixture()
    print(json.dumps(res, indent=2, ensure_ascii=False))
