"""Regression tests for production-readiness audit fixes."""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_hindi_postfix_normalises_trailing_decimal_zeroes_and_institutions():
    from pipeline.hindi_postfix import fix_pair, strict_problems

    en = "Lok Sabha discussed a Rs 1.50 lakh crore scheme."
    hi = "लोक सभा ने ₹1.5 लाख करोड़ की योजना पर चर्चा की।"
    assert not strict_problems(en, hi)
    assert fix_pair(en, hi, strict=True) == hi

    assert fix_pair(
        "High Court & Rajya Sabha review",
        "High Court और Rajya Sabha की समीक्षा",
        strict=True,
    ) == "उच्च न्यायालय और राज्य सभा की समीक्षा"


def test_period_translator_uses_strict_devanagari_prompt_and_expanded_budget(monkeypatch):
    from pipeline import ai_translator, hindi_postfix, period_builder

    system, user = ai_translator._build_prompt("India signed an MoU with France.", "period")
    assert "Devanagari script" in system
    assert "ALL-CAPS acronyms" in system
    assert "digest bullet" in user

    captured = {}

    def fake_budgeted(max_calls=20, budget_s=45.0, task="general"):
        captured["max_calls"] = max_calls
        captured["budget_s"] = budget_s
        captured["task"] = task
        return None, None

    monkeypatch.setattr(hindi_postfix, "budgeted_translators", fake_budgeted)
    period_builder._period_translators()
    assert captured == {"max_calls": 140, "budget_s": 480.0, "task": "period"}


def test_mcq_history_path_honours_env_override_and_clean_repo_state(tmp_path, monkeypatch):
    from pipeline import mcq_history

    override = tmp_path / "isolated_mcq_history.json"
    monkeypatch.setenv("ALP_MCQ_HISTORY_PATH", str(override))
    assert mcq_history.history_path() == override

    committed = json.loads((ROOT / "state" / "mcq_history.json").read_text(encoding="utf-8"))
    leaked = [k for k, v in (committed.get("questions") or {}).items() if isinstance(v, dict) and v.get("type") == "test"]
    assert leaked == [], f"Polluted test keys found in state/mcq_history.json: {leaked}"


def test_workflow_hardening_fixes():
    monthly = (ROOT / ".github/workflows/monthly.yml").read_text(encoding="utf-8")
    weekly = (ROOT / ".github/workflows/weekly.yml").read_text(encoding="utf-8")
    auto_heal = (ROOT / ".github/workflows/auto-heal.yml").read_text(encoding="utf-8")
    keepalive = (ROOT / ".github/workflows/keepalive.yml").read_text(encoding="utf-8")
    facts = (ROOT / ".github/workflows/refresh-current-facts.yml").read_text(encoding="utf-8")

    assert ".date().replace(day=1).isoformat()" in monthly
    assert "ALP_LLM: ${{ vars.LLM_MODEL || 'auto' }}" in monthly
    assert "ALP_LLM: ${{ vars.LLM_MODEL || 'auto' }}" in weekly
    assert 'DRY_RUN: "1"' in auto_heal and 'ALP_MCQ_HISTORY: "0"' in auto_heal
    assert "git add state/healing_history.json state/jobs.json" in auto_heal
    assert "POLLINATIONS_API_KEY:" in keepalive and "SILICONFLOW_API_KEY:" in keepalive
    assert "TELEGRAM_CHANNEL_ID:" in keepalive
    assert "POLLINATIONS_API_KEY:" in facts and "OPENAI_API_KEY:" in facts


def test_telegram_agents_wrap_main_with_publication_lock():
    pub = (ROOT / "agents/22_telegram_publisher.py").read_text(encoding="utf-8")
    pin = (ROOT / "agents/23_telegram_pin_verifier.py").read_text(encoding="utf-8")
    for src in (pub, pin):
        assert "def _main_locked()" in src
        assert 'with file_lock(lock_path):' in src
        assert '"telegram-publication.lock"' in src


def test_dec12_rupee_ellipsis_and_isolated_matra_sanitization():
    from pipeline import content_sanitizer as cs, hindi_editor as he
    from src import generate_pdf as gp

    # Cover/TOC/Gallery teaser clipping right after "62,500 करोड़ रुपये की..."
    teaser = "सरकार ने घरेलू मूल्य वृद्धि को बढ़ावा देना के लिए 62,500 करोड़ रुपये की…"
    cleaned = gp._clean_teaser_ellipsis(teaser)
    assert not cleaned.rstrip("…").endswith("रुपये")
    assert "62,500" not in cleaned

    # clip_dangling must not turn a numeric rupee sentence >=40 chars into "रुपये…"
    num_sent = "केंद्र सरकार ने किसानों को सीधी सहायता हेतु आवंटित किए 62,500 करोड़ रुपये"
    clipped = cs.clip_dangling(num_sent)
    assert not clipped.endswith("…")
    assert clipped.endswith("रुपये।")

    # Isolated combining matra / split anusvara repairs in both HTML stripping and hindi_editor
    assert gp._strip_html("मे<b>ं</b> और क<b>ा</b>र्यक्रम रुपये \u093e") == "में और का र्यक्रम रुपये"
    assert he.edit_hindi_text("मे ं और क ा र्यक्रम योजना \u0947") == "में और का र्यक्रम योजना"


def test_devanagari_in_english_headline_routes_through_shaper(tmp_path):
    from reportlab.platypus import Paragraph
    from src import generate_pdf as gp

    mixed = gp.text_flowable("Government launches विकसित कृषि अभियान", gp.STYLES["topic_headline"], width=400)
    assert isinstance(mixed, gp._HindiTextFlowable)
    latin = gp.text_flowable("Government launches Agriculture Mission", gp.STYLES["topic_headline"], width=400)
    assert isinstance(latin, Paragraph)

    # Full minimal PDF build with Devanagari inside headline_en must have zero unshaped_devanagari
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location("qa19_dec12_test", str(ROOT / "agents" / "19_pdf_qa.py"))
    qa = importlib.util.module_from_spec(spec)
    sys.modules["qa19_dec12_test"] = qa
    spec.loader.exec_module(qa)  # type: ignore[union-attr]

    content = {
        "job_id": "daily_2026-12-12",
        "edition_date": "2026-12-12",
        "items": [
            {
                "event_id": "e1",
                "category": "Agriculture",
                "headline_en": "Centre launches विकसित कृषि संकल्प अभियान for farmers",
                "headline_hi": "केंद्र ने किसानों के लिए विकसित कृषि संकल्प अभियान शुरू किया।",
                "summary_en": "The Union Ministry of Agriculture launched the campaign to support farmers across India.",
                "summary_hi": "केंद्रीय कृषि मंत्रालय ने देश भर के किसानों की सहायता के लिए यह अभियान शुरू किया।",
                "key_points_en": ["It provides ₹62,500 crore support for domestic value addition."],
                "key_points_hi": ["यह घरेलू मूल्य संवर्धन के लिए ₹62,500 करोड़ की सहायता प्रदान करता है।"],
                "source_name": "PIB",
            }
        ],
    }
    mcqs = [
        {
            "event_id": "e1",
            "question_en": "How much support was announced under the agricultural value-addition drive?",
            "question_hi": "कृषि मूल्य संवर्धन अभियान के तहत कितनी सहायता की घोषणा की गई?",
            "options": ["₹62,500 crore / ₹62,500 करोड़", "₹10,000 crore / ₹10,000 करोड़", "₹25,000 crore / ₹25,000 करोड़", "₹40,000 crore / ₹40,000 करोड़"],
            "correct": "A",
            "explanation_en": "The campaign provides ₹62,500 crore support for domestic value addition.",
            "explanation_hi": "अभियान घरेलू मूल्य संवर्धन के लिए ₹62,500 करोड़ की सहायता प्रदान करता है।",
        }
    ]
    out_pdf = tmp_path / "test_shaping.pdf"
    gp.generate_pdf(content, mcqs, output_path=str(out_pdf))
    doc = qa.open_pdf_document(out_pdf)
    try:
        rep = qa.QAReport(out_pdf.name)
        text = qa.extract_text(doc)
        qa.check_devanagari_shaping(rep, doc, text)
        qa.check_editorial_quality(rep, text)
    finally:
        doc.close()
    assert not any(i.code == "unshaped_devanagari" for i in rep.issues), rep.issues
    assert not any(i.code == "isolated_hindi_matra" for i in rep.issues), rep.issues


def test_stage16_first_valid_and_stage17_reserve_backfill(tmp_path, monkeypatch):
    import importlib
    from pipeline import mcq_builder, state as pstate

    bad_mcq = {
        "event_id": "e1",
        "type": "llm-schema",
        "question_en": "Which organisation launched the new farm scheme?",
        "question_hi": "English only question without Devanagari",  # rejected by examine_mcq & hindi_errors
        "options": ["NABARD", "SEBI", "ISRO", "DRDO"],
        "correct": "A",
        "explanation_en": "NABARD launched the farm scheme for rural credit.",
        "explanation_hi": "नाबार्ड ने ग्रामीण ऋण के लिए कृषि योजना शुरू की।",
    }
    good_mcq = {
        "event_id": "e1",
        "type": "concept",
        "question_en": "Which institution provides refinance support to rural cooperative banks?",
        "question_hi": "कौन सा संस्थान ग्रामीण सहकारी बैंकों को पुनर्वित्त सहायता प्रदान करता है?",
        "options": [
            "NABARD / नाबार्ड",
            "SEBI / सेबी",
            "TRAI / ट्राई",
            "FSSAI / एफएसएसएआई",
        ],
        "correct": "A",
        "explanation_en": "NABARD provides refinance support to rural cooperative banks across India.",
        "explanation_hi": "नाबार्ड देश भर के ग्रामीण सहकारी बैंकों को पुनर्वित्त सहायता प्रदान करता है।",
    }
    item1 = {
        "event_id": "e1",
        "headline_en": "NABARD expands rural credit support",
        "headline_hi": "नाबार्ड ने ग्रामीण ऋण सहायता का विस्तार किया",
        "summary_en": "NABARD provides refinance support to rural cooperative banks across India.",
        "summary_hi": "नाबार्ड देश भर के ग्रामीण सहकारी बैंकों को पुनर्वित्त सहायता प्रदान करता है।",
    }
    picked, _ = mcq_builder.first_valid([bad_mcq, good_mcq], item1, set())
    assert picked is not None and picked["question_en"] == good_mcq["question_en"]

    # Stage 17 reserve replacement when an already-chosen MCQ is rejected
    monkeypatch.setattr(pstate, "CONTENT_DIR", tmp_path / "content")
    monkeypatch.setattr(pstate, "MCQ_DIR", tmp_path / "mcq")
    (tmp_path / "content").mkdir()
    (tmp_path / "mcq").mkdir()
    res_item = {
        "event_id": "r1",
        "headline_en": "RBI keeps repo rate unchanged at 6.5 percent",
        "headline_hi": "आरबीआई ने रेपो दर 6.5 प्रतिशत पर अपरिवर्तित रखी",
        "summary_en": "The Reserve Bank of India in Maharashtra kept the policy repo rate at 6.5 percent.",
        "summary_hi": "भारतीय रिज़र्व बैंक ने नीतिगत रेपो दर को 6.5 प्रतिशत पर अपरिवर्तित रखा।",
        "key_points_en": ["The Reserve Bank of India kept the repo rate steady at 6.5 percent."],
        "key_points_hi": ["भारतीय रिज़र्व बैंक ने रेपो दर 6.5 प्रतिशत पर स्थिर रखी।"],
    }
    pstate.write_json_atomic(pstate.data_path(pstate.CONTENT_DIR, "daily_test"), {
        "items": [item1],
        "reserve_items": [res_item],
    })
    pstate.write_json_atomic(pstate.data_path(pstate.MCQ_DIR, "daily_test"), [bad_mcq, good_mcq])

    mod17 = importlib.import_module("agents.17_mcq_validator")
    monkeypatch.setattr(
        "pipeline.content.validate_mcqs",
        lambda mcqs, items: ([m for m in mcqs if m.get("event_id") != "e1"], [m for m in mcqs if m.get("event_id") == "e1"]),
    )
    monkeypatch.setattr("pipeline.mcq_examiner.examine_mcq_set", lambda mcqs, items: (mcqs, [], {"approved": len(mcqs), "total": len(mcqs)}))
    monkeypatch.setattr(
        "pipeline.mcq_builder.candidates_for_item",
        lambda ci, ev, pools, all_items: [dict(good_mcq, event_id=ci["event_id"])],
    )
    monkeypatch.setattr("pipeline.mcq_builder.first_valid", lambda cands, ci, seen_q: (cands[0], []))

    agent = mod17.Agent("daily_test", "daily", {})
    res = agent.run()
    assert res["validation_status"] == "PASSED"
    updated = pstate.read_json(pstate.data_path(pstate.CONTENT_DIR, "daily_test"))
    assert [i["event_id"] for i in updated["items"]] == ["r1"]
    assert updated["reserve_items"] == []
