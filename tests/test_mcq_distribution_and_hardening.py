# -*- coding: utf-8 -*-
"""Tests for 85/5/5/5 MCQ distribution, AI router hardening, robots.txt Python 3.11
compatibility, clean_url provenance, and offline recall/precision benchmark."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import socket

import pytest

from pipeline import ai_router, article_fetcher as af
from pipeline.content import _evidence_text, _qkey, validate_mcqs
from pipeline.mcq_builder import candidates_for_item
from pipeline.mcq_distribution import (
    CATEGORY_PRIORITY,
    compute_category_quotas,
    enforce_mcq_distribution,
)
from pipeline.mcq_examiner import examine_mcq, examine_mcq_set
from pipeline.persistence import redact
from scripts import benchmark_recall_precision as brp

ROOT = Path(__file__).resolve().parents[1]


def test_mcq_85_5_5_5_hamilton_rounding_and_transparency():
    q20 = compute_category_quotas(20)
    assert q20["target_counts"] == {
        "current_affairs": 17,
        "static_gk": 1,
        "agriculture": 1,
        "quick_bites": 1,
    }
    assert sum(q20["target_counts"].values()) == 20

    q28 = compute_category_quotas(28)
    assert sum(q28["target_counts"].values()) == 28
    assert q28["target_counts"]["current_affairs"] == 24
    assert q28["target_counts"]["agriculture"] >= 1
    assert q28["target_counts"]["static_gk"] >= 1
    assert q28["target_counts"]["quick_bites"] >= 1
    assert q28["rounding_method"] == "largest_remainder_hamilton"

    for n in (10, 15, 25, 28, 40):
        q = compute_category_quotas(n)
        assert sum(q["target_counts"].values()) == n


def test_enforce_mcq_distribution_passes_validators():
    from pipeline.content import _build_pools

    items = [
        {
            "event_id": "ev-1",
            "category": "Economy",
            "headline_en": "RBI retains repo rate at 6.50 percent in Maharashtra policy review",
            "headline_hi": "आरबीआई ने महाराष्ट्र नीति समीक्षा में रेपो दर 6.50 प्रतिशत पर बरकरार रखी",
            "summary_en": "The Reserve Bank of India retained the repo rate at 6.50 percent while reviewing liquidity in Maharashtra.",
            "key_points_en": ["RBI kept policy repo rate unchanged at 6.50 percent in Maharashtra review."],
            "key_points_hi": ["आरबीआई ने महाराष्ट्र समीक्षा में नीतिगत रेपो दर 6.50 प्रतिशत पर अपरिवर्तित रखी।"],
            "exam_fact_en": "RBI regulates monetary policy in India.",
        },
        {
            "event_id": "ev-2",
            "category": "Agriculture",
            "headline_en": "ICAR and NABARD launch Kharif soil health mission in Rajasthan",
            "headline_hi": "आईसीएआर और नाबार्ड ने राजस्थान में खरीफ मृदा स्वास्थ्य मिशन शुरू किया",
            "summary_en": "ICAR and NABARD launched a new Kharif crop and soil health mission across Rajasthan with Rs 1200 crore support.",
            "key_points_en": ["ICAR and NABARD launched the Kharif soil health mission in Rajasthan."],
            "key_points_hi": ["आईसीएआर और नाबार्ड ने राजस्थान में खरीफ मृदा स्वास्थ्य मिशन शुरू किया।"],
            "exam_fact_en": "NABARD supports rural credit and agriculture infrastructure.",
            "static_gk_pairs": [
                {"en": "NABARD is headquartered in Mumbai, Maharashtra.", "hi": "नाबार्ड का मुख्यालय मुंबई, महाराष्ट्र में स्थित है।"},
            ],
        },
        {
            "event_id": "ev-3",
            "category": "National",
            "headline_en": "Union Government approves green hydrogen corridor in Gujarat",
            "headline_hi": "केंद्र सरकार ने गुजरात में हरित हाइड्रोजन कॉरिडोर को मंजूरी दी",
            "summary_en": "The Union Cabinet approved a green hydrogen corridor in Gujarat with Rs 4500 crore outlay.",
            "key_points_en": ["The green hydrogen corridor in Gujarat will accelerate clean industrial fuel adoption."],
            "key_points_hi": ["गुजरात में हरित हाइड्रोजन कॉरिडोर स्वच्छ औद्योगिक ईंधन को बढ़ावा देगा।"],
            "exam_fact_en": "National Green Hydrogen Mission targets 5 MMT annual capacity by 2030.",
        },
    ]
    reserves = [
        {
            "event_id": "ev-4",
            "category": "National",
            "headline_en": "ISRO successfully tests cryogenic engine in Tamil Nadu",
            "headline_hi": "इसरो ने तमिलनाडु में क्रायोजेनिक इंजन का सफल परीक्षण किया",
            "summary_en": "ISRO completed a flight-duration cryogenic engine test at Mahendragiri in Tamil Nadu.",
            "key_points_en": ["ISRO tested the cryogenic engine at Mahendragiri in Tamil Nadu."],
            "key_points_hi": ["इसरो ने तमिलनाडु के महेंद्रगिरि में क्रायोजेनिक इंजन का परीक्षण किया।"],
            "exam_fact_en": "ISRO propulsion complex is located at Mahendragiri.",
        }
    ]
    all_pool_items = items + reserves
    pools = _build_pools(all_pool_items)

    def _valid(cand, ci, sq):
        if _qkey(cand.get("question_en")) in sq:
            return False
        ok, _ = validate_mcqs([cand], [ci])
        if not ok:
            return False
        return bool(examine_mcq(cand, ci, blind_verify=False).get("passed", True))

    seed_mcqs = []
    seen = set()
    for ci in items:
        cands = candidates_for_item(ci, _evidence_text(ci), pools, all_pool_items)
        for c in cands:
            if _valid(c, ci, seen):
                seen.add(_qkey(c["question_en"]))
                seed_mcqs.append(c)
                break

    out_mcqs, out_items, _rem_res, rep = enforce_mcq_distribution(
        seed_mcqs,
        items,
        reserves,
        target_total=20,
        evidence_fn=_evidence_text,
        candidates_fn=lambda ci, ev: candidates_for_item(ci, ev, pools, all_pool_items),
        validator_fn=_valid,
        qkey_fn=_qkey,
    )
    assert rep["actual_counts"]["static_gk"] >= 1
    assert rep["actual_counts"]["agriculture"] >= 1
    assert rep["actual_counts"]["quick_bites"] >= 1
    assert set(rep["actual_counts"].keys()) == set(CATEGORY_PRIORITY)

    valid_all, rej = validate_mcqs(out_mcqs, out_items)
    assert rej == []
    ex_pass, ex_rej, _ = examine_mcq_set(valid_all, out_items)
    assert ex_rej == []
    assert len(ex_pass) == len(out_mcqs)


def test_ai_router_blocks_code_models_and_redacts_secrets():
    assert ai_router._is_candidate_text_model("mistral", "mistral-code-fim-latest") is False
    assert ai_router._is_candidate_text_model("mistral", "codestral-latest") is False
    assert ai_router._is_candidate_text_model("mistral", "devstral-small-2505") is False
    assert "mistral" in ai_router._PREFERRED_ONLY

    secret = "sk-test-secret-1234567890abcdef"
    masked = redact(f"HTTP 401 error with token {secret}", {"LLM_API_KEY": secret})
    assert secret not in masked
    assert "[REDACTED]" in masked


def test_robots_checker_python311_compatible_and_clean_url(monkeypatch):
    public_resolver = lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]  # noqa: E731

    class _Resp:
        def __init__(self, body: bytes):
            self.status_code = 200
            self.headers = {"Content-Type": "text/plain"}
            self._body = body
            self.url = "https://example.com/robots.txt"
        def iter_content(self, n=8192):
            yield self._body
        def close(self):
            pass

    monkeypatch.setattr(af.requests, "get", lambda *a, **k: _Resp(b"User-agent: *\nDisallow: /\nCrawl-delay: 120\n"))
    cfg = af.default_config()
    checker = af.RobotsChecker(cfg, None, resolver=public_resolver)
    allowed, reason, delay = checker.allowed("https://example.com/news/1")
    assert allowed is False
    assert reason == "robots_denied"
    assert 0 < delay <= 5.0

    spec = importlib.util.spec_from_file_location("sf01", ROOT / "pipeline" / "01_source_fetch.py")
    sf = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sf)
    cleaned = sf.clean_url("https://news.google.com/url?url=https%3A%2F%2Fpib.gov.in%2FPressRelease.aspx%3FPRID%3D123%26utm_source%3Drss%26fbclid%3Dabc")
    assert cleaned == "https://pib.gov.in/PressRelease.aspx?PRID=123"


def test_offline_recall_precision_benchmark():
    res = brp.evaluate_fixture()
    assert res["benchmark_scope"] == "offline_historical_fixture"
    assert res["total_articles"] == 16
    assert res["recall"] == 1.0
    assert res["precision"] >= 0.9
