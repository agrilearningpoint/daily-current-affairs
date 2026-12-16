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
    FORMAT_PRIORITY,
    VALID_QUESTION_FORMATS,
    compute_category_quotas,
    compute_format_quotas,
    enforce_format_distribution,
    enforce_mcq_distribution,
    validate_question_formats,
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


def test_question_format_85_5_5_5_independent_from_content_category():
    from pipeline.content import _build_pools

    fq20 = compute_format_quotas(20)
    assert fq20["target_counts"] == {
        "straight": 17,
        "statement_based": 1,
        "correctly_matched": 1,
        "not_incorrect": 1,
    }
    assert sum(fq20["target_counts"].values()) == 20

    # Small sample rounding transparency (n=14)
    fq14 = compute_format_quotas(14)
    assert sum(fq14["target_counts"].values()) == 14
    assert "small_sample_n=14" in fq14["small_sample_note"]

    items = [
        {
            "event_id": "ev-fmt-1",
            "category": "Economy",
            "headline_en": "RBI retains repo rate at 6.50 percent in policy review",
            "headline_hi": "आरबीआई ने नीति समीक्षा में रेपो दर 6.50 प्रतिशत पर बरकरार रखी",
            "summary_en": "The Reserve Bank of India in Maharashtra kept the repo rate at 6.50 percent.",
            "key_points_en": [
                "Monetary Policy Committee voted to preserve macroeconomic price stability.",
                "Reserve Bank of India reviewed liquidity across Maharashtra banking hubs.",
            ],
            "key_points_hi": [
                "मौद्रिक नीति समिति ने समष्टि आर्थिक मूल्य स्थिरता बनाए रखने के लिए मतदान किया।",
                "भारतीय रिज़र्व बैंक ने महाराष्ट्र के बैंकिंग केंद्रों में तरलता की समीक्षा की।",
            ],
        },
        {
            "event_id": "ev-fmt-2",
            "category": "Agriculture",
            "headline_en": "Centre launches solar irrigation grid across four northern regions",
            "headline_hi": "केंद्र ने चार उत्तरी क्षेत्रों में सौर सिंचाई ग्रिड शुरू किया",
            "summary_en": "The Ministry of Agriculture launched solar irrigation pilots in Punjab, Haryana, Rajasthan, and Uttar Pradesh with NABARD support.",
            "key_points_en": [
                "Punjab, Haryana, Rajasthan, and Uttar Pradesh will deploy solar pumps for farmers.",
                "NABARD extends concessional refinance for rural solar micro-grids.",
            ],
            "key_points_hi": [
                "पंजाब, हरियाणा, राजस्थान और उत्तर प्रदेश में किसानों के लिए सौर पंप लगाए जाएंगे।",
                "नाबार्ड ग्रामीण सौर माइक्रो-ग्रिड के लिए रियायती पुनर्वित्त प्रदान करता है।",
            ],
        },
        {
            "event_id": "ev-fmt-3",
            "category": "National",
            "headline_en": "ISRO completes cryogenic propulsion test in Tamil Nadu",
            "headline_hi": "इसरो ने तमिलनाडु में क्रायोजेनिक प्रणोदन परीक्षण पूरा किया",
            "summary_en": "ISRO completed a flight-duration cryogenic engine test in Tamil Nadu.",
            "key_points_en": [
                "The cryogenic stage supports upcoming heavy-lift launch vehicle missions.",
            ],
            "key_points_hi": [
                "क्रायोजेनिक चरण आगामी भारी-लिफ्ट प्रक्षेपण यान अभियानों का समर्थन करता है।",
            ],
        },
    ]
    pools = _build_pools(items)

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
        for cand in candidates_for_item(ci, _evidence_text(ci), pools, items):
            if _valid(cand, ci, seen):
                seen.add(_qkey(cand["question_en"]))
                cand["mcq_category"] = "agriculture" if ci["event_id"] == "ev-fmt-2" else "current_affairs"
                seed_mcqs.append(cand)
                break

    before_categories = {m["event_id"]: m["mcq_category"] for m in seed_mcqs}
    # Add extra copies of straight questions to simulate 10+ MCQs so 5% quotas trigger
    expanded = list(seed_mcqs)
    for idx in range(18):
        clone = dict(seed_mcqs[idx % len(seed_mcqs)])
        clone["question_en"] = f"{clone['question_en']} (set {idx})"
        clone["mcq_category"] = "static_gk" if idx == 0 else ("quick_bites" if idx == 1 else clone["mcq_category"])
        expanded.append(clone)
    before_categories_by_idx = [m["mcq_category"] for m in expanded]

    out_mcqs, fmt_rep = enforce_format_distribution(
        expanded,
        items,
        evidence_fn=_evidence_text,
        validator_fn=_valid,
        qkey_fn=_qkey,
    )
    # Content category dimension MUST remain strictly unchanged when format distribution runs
    assert [m["mcq_category"] for m in out_mcqs] == before_categories_by_idx
    assert set(fmt_rep["actual_counts"].keys()) == set(FORMAT_PRIORITY)
    assert sum(fmt_rep["actual_counts"].values()) == len(out_mcqs)
    assert fmt_rep["actual_counts"]["statement_based"] >= 1
    assert fmt_rep["actual_counts"]["correctly_matched"] >= 1
    assert fmt_rep["actual_counts"]["not_incorrect"] >= 1
    assert all(m.get("question_type") in VALID_QUESTION_FORMATS for m in out_mcqs)

    # Every generated MCQ passes full validator + examiner
    valid_all, rej = validate_mcqs(out_mcqs, items, require_question_type=True)
    assert rej == []
    ex_pass, ex_rej, _ = examine_mcq_set(valid_all, items)
    assert ex_rej == []
    assert len(ex_pass) == len(out_mcqs)


def test_question_format_validator_rejects_invalid_and_never_fabricates():
    from pipeline.content import _build_pools

    bad_missing = {
        "question_en": "Which Indian state launched this solar pump initiative?",
        "question_hi": "किस भारतीय राज्य ने यह सौर पंप पहल शुरू की?",
        "options": ["Punjab", "Kerala", "Goa", "Bihar", "Assam"],
        "correct": "A",
        "event_id": "e1",
    }
    bad_unknown = dict(bad_missing, question_type="fabricated_type")
    bad_mismatch = {
        "question_type": "straight",
        "question_en": "Which of the following is NOT associated with this solar scheme?",
        "question_hi": "निम्नलिखित में से कौन-सा इस सौर योजना से संबद्ध नहीं है?",
        "options": ["Punjab", "Kerala", "Goa", "Bihar", "Assam"],
        "correct": "A",
        "event_id": "e1",
    }
    valid, rej, rep = validate_question_formats([bad_missing, bad_unknown, bad_mismatch], strict=True)
    assert valid == []
    assert len(rej) == 3
    assert rep["rejected_count"] == 3
    assert sum(rep["actual_counts"].values()) == 0

    # No-fabrication test: items without >=4 same-type entities cannot produce not_incorrect MCQs
    simple_items = [{
        "event_id": "ev-simple",
        "headline_en": "ISRO tests cryogenic engine in Tamil Nadu",
        "headline_hi": "इसरो ने तमिलनाडु में क्रायोजेनिक इंजन का परीक्षण किया",
        "summary_en": "ISRO completed a cryogenic engine test in Tamil Nadu.",
        "key_points_en": ["ISRO completed the cryogenic test in Tamil Nadu."],
        "key_points_hi": ["इसरो ने तमिलनाडु में क्रायोजेनिक परीक्षण पूरा किया।"],
    }]
    pools = _build_pools(simple_items)
    base = next(
        c for c in candidates_for_item(simple_items[0], _evidence_text(simple_items[0]), pools, simple_items)
        if validate_mcqs([c], simple_items)[0]
    )
    clones = [dict(base, question_en=f"{base['question_en']} ({i})") for i in range(20)]
    out_mcqs, fmt_rep = enforce_format_distribution(
        clones,
        simple_items,
        evidence_fn=_evidence_text,
        validator_fn=lambda c, ci, sq: _qkey(c.get("question_en")) not in sq and bool(validate_mcqs([c], [ci])[0]),
        qkey_fn=_qkey,
    )
    # Must NOT fabricate a fake not_incorrect question when story lacks >=4 grounded entities
    assert fmt_rep["actual_counts"]["not_incorrect"] == 0
    assert fmt_rep["target_counts"]["not_incorrect"] == 1
    assert fmt_rep["count_deviations"]["not_incorrect"] == -1

