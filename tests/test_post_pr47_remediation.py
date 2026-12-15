# -*- coding: utf-8 -*-
"""Regression tests for post-PR47 Daily reserve/429/routing, Monthly legacy content, and QA fixes."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load(rel: str, mod_name: str):
    spec = importlib.util.spec_from_file_location(mod_name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


# =============================================================================
# Phase 2: Daily reserves, Stage 12 overflow, Stage 16 classification, Supervisor, 429 backoff
# =============================================================================
def _make_verified_item(eid: str, title: str, *, complete_hi: bool = True, live_ver: bool = True):
    return {
        "event_id": eid,
        "headline_en": title,
        "headline_hi": f"हिंदी शीर्षक {eid}" if complete_hi else title,
        "summary_en": f"{title} summary with verified details for exam preparation.",
        "summary_hi": f"परीक्षा के लिए {eid} का सत्यापित विवरण।" if complete_hi else title,
        "key_points_en": [f"{title} key fact 1 with 15 crore allocation."],
        "key_points_hi": [f"{eid} मुख्य तथ्य 15 करोड़ आवंटन के साथ।" if complete_hi else title],
        "detailed_explanation_en": f"{title} was officially released by PIB for competitive exams.",
        "detailed_explanation_hi": f"{eid} पीआईबी द्वारा आधिकारिक रूप से जारी किया गया।" if complete_hi else title,
        "source_url": f"https://pib.gov.in/{eid}",
        "source_name": "PIB",
        "needs_review": False,
        "translation_incomplete": not complete_hi,
        "verification_passed": live_ver,
        "is_verified": live_ver,
        "provenance_verified": live_ver,
        "verification_mode": "live" if live_ver else "fallback",
    }


def test_stage12_replenishes_reserves_from_scored_overflow_and_keeps_untranslated_out(monkeypatch, tmp_path):
    mod = _load("agents/12_content_editor.py", "a12_overflow_test")
    import pipeline.agent_context as agent_context
    import pipeline.artifacts as artifacts
    import pipeline.content as content
    import pipeline.state as state

    sel_path = tmp_path / "selected.json"
    scored_path = tmp_path / "scored.json"
    out_path = tmp_path / "content.json"

    primary = [_make_verified_item(f"p{i}", f"Primary verified agriculture story {i}") for i in range(4)]
    reserves = [_make_verified_item(f"r{i}", f"Reserve story {i}") for i in range(2)]
    overflow_ok = [_make_verified_item(f"s{i}", f"Scored verified overflow story {i}") for i in range(5)]
    overflow_bad = _make_verified_item("s_bad", "Unverified rumor item", live_ver=False)
    overflow_untr = _make_verified_item("s_untr", "Untranslated English-only item", complete_hi=False, live_ver=True)

    sel_path.write_text(json.dumps({"items": primary, "reserves": reserves}), encoding="utf-8")
    scored_path.write_text(json.dumps({"items": primary + reserves + [overflow_bad, overflow_untr] + overflow_ok}), encoding="utf-8")

    class Ctx:
        job_id, job_type, job_date = "daily_2026-12-15", "daily", "2026-12-15"

        def find_input(self, kind):
            return str(scored_path if kind == "scored" else sel_path)

        def output_path(self, kind):
            return out_path

    def fake_build(batch, job):
        built = []
        for x in batch:
            row = dict(x)
            # Mark reserves untranslated to force scored overflow usage!
            if str(row["event_id"]).startswith("r"):
                row["translation_incomplete"] = True
                row["needs_review"] = True
            elif row.get("translation_incomplete"):
                row["needs_review"] = True
            built.append(row)
        return {"items": built, "translation_stats": {"ai_passed": len(built)}}

    written = {}
    monkeypatch.setattr(agent_context, "get_context", lambda: Ctx())
    monkeypatch.setattr(artifacts, "read_news_items", lambda p: list(primary))
    monkeypatch.setattr(artifacts, "news_items", lambda d: list(d.get("items") or []))
    monkeypatch.setattr(content, "build_content", fake_build)
    monkeypatch.setattr(content, "refresh_content_summaries", lambda c: None)
    monkeypatch.setattr(state, "write_json_atomic", lambda p, d: written.update(data=d))
    monkeypatch.setenv("DRY_RUN", "0")
    monkeypatch.setenv("ALP_ALLOW_FALLBACK_TRANSLATION", "0")
    monkeypatch.setenv("ALP_CONTENT_SPARES", "4")

    rc = mod.main()
    assert rc == 0
    saved = written["data"]
    assert len(saved["items"]) == 4
    res_ids = [r["event_id"] for r in saved["reserve_items"]]
    assert len(res_ids) >= 4
    assert "s_bad" not in res_ids
    assert "s_untr" not in res_ids
    assert saved["stage12_stats"]["overflow_scored_used"] >= 4


def test_stage16_classifies_rate_limit_vs_grounding_and_tracks_exhausted_reserves(tmp_path, monkeypatch):
    from pipeline import ai_router, state as pstate

    monkeypatch.setattr(pstate, "ROOT", tmp_path)
    monkeypatch.setattr(pstate, "CONTENT_DIR", tmp_path / "data/content")
    monkeypatch.setattr(pstate, "MCQ_DIR", tmp_path / "data/mcq")
    monkeypatch.setenv("ALP_MCQ_HISTORY_PATH", str(tmp_path / "state/mcq_history.json"))
    monkeypatch.setenv("ALP_MEMORY_PATH", str(tmp_path / "state/importance_memory.json"))
    (tmp_path / "data/content").mkdir(parents=True)
    (tmp_path / "data/mcq").mkdir(parents=True)
    (tmp_path / "state/locks").mkdir(parents=True)

    job_id = "daily_2026-12-15"
    items = [_make_verified_item(f"ev_{i}", f"Story {i} on RBI policy rates") for i in range(1, 16)]
    reserves = [_make_verified_item("ev_16", "Reserve story 16 on NABARD scheme")]
    pstate.write_json_atomic(
        pstate.data_path(pstate.CONTENT_DIR, job_id),
        {"items": items, "reserve_items": reserves},
    )

    a16 = _load("agents/16_mcq_generator.py", "a16_diag_test")
    import pipeline.mcq_schema as ms
    import pipeline.mcq_builder as mb
    import pipeline.content as pc

    monkeypatch.setattr(ms, "llm_mode_enabled", lambda: True)
    llm_calls = []
    monkeypatch.setattr(ms, "generate_llm_mcqs", lambda b, *a, **k: llm_calls.append(len(b)) or {})
    # Simulate fleet rate-limit active: _llm_for / _llm_for_one must NOT hammer providers
    monkeypatch.setattr(ai_router, "all_providers_recovery_wait", lambda: 45.0)
    monkeypatch.setattr(ai_router, "ai_time_left", lambda: 10.0)  # skip sleep to test fast
    monkeypatch.setattr(ai_router, "last_failure_kind", lambda: ai_router.FailureType.RATE_LIMIT)

    def fake_cands(ci, ev, pools, all_items, llm, vctx):
        # Drop ev_1, ev_2, ev_3 cleanly; reserve ev_16 fills only 1 slot (15 - 3 + 1 = 13 < 15)
        if ci["event_id"] in {"ev_1", "ev_2", "ev_3"}:
            return []
        return [{
            "event_id": ci["event_id"],
            "question_en": f"Which organisation leads initiative {ci['event_id']}?",
            "question_hi": f"कौन सा संगठन {ci['event_id']} पहल का नेतृत्व करता है?",
            "options": ["RBI", "SEBI", "NABARD", "ISRO", "DRDO"],
            "options_hi": ["आरबीआई", "सेबी", "नाबार्ड", "इसरो", "डीआरडीओ"],
            "correct": "A",
            "explanation_en": f"RBI leads initiative {ci['event_id']} according to official data.",
            "explanation_hi": f"आधिकारिक आंकड़ों के अनुसार आरबीआई {ci['event_id']} पहल का नेतृत्व करता है।",
            "type": "test",
        }]

    monkeypatch.setattr(mb, "candidates_for_item", fake_cands)
    monkeypatch.setattr(mb, "first_valid", lambda cands, ci, seen: ((cands[0], []) if cands else (None, ["declined"])))
    monkeypatch.setattr(pc, "validate_mcqs", lambda mcqs, its: (mcqs, []))

    a16.Agent(job_id, "daily", {}).run()
    assert llm_calls == [15]  # batch called once; 15 individual _llm_for_one calls skipped while all providers cooled down
    out_content = pstate.read_json(pstate.data_path(pstate.CONTENT_DIR, job_id))
    rec = out_content["mcq_reconciliation"]
    assert rec["final"] == 13
    assert rec["promoted_reserves"] == 1
    assert rec["reserves_exhausted"] is True
    assert rec["provider_outage_drops"] == 3


def test_supervisor_routes_exhausted_shortfall_to_stage12_then_fails_fast(tmp_path):
    from pipeline.persistence import write_json_atomic
    from pipeline.supervisor import MasterSupervisor

    (tmp_path / "config").mkdir(parents=True)
    (tmp_path / "logs/qa").mkdir(parents=True)
    (tmp_path / "data/content").mkdir(parents=True)
    (tmp_path / "config/supervisor_policy.json").write_text(
        (ROOT / "config/supervisor_policy.json").read_text(encoding="utf-8"), encoding="utf-8"
    )
    job = "daily_2026-12-15"
    qa = {"job_id": job, "passed": False, "issues": [{"severity": "error", "code": "edition_story_shortfall", "message": "short"}]}
    write_json_atomic(tmp_path / f"logs/qa/{job}_qa.json", qa)
    write_json_atomic(tmp_path / f"data/content/{job}.json", {
        "items": [],
        "reserve_items": [],
        "mcq_reconciliation": {"target": 18, "final": 10, "promoted_reserves": 0, "reserves_exhausted": True},
    })
    sup = MasterSupervisor(tmp_path, job, "daily", "2026-12-15")
    # Since reserves are exhausted already, routing goes directly to 12_content_editor
    assert sup._infer_qa_repair_target(qa) == "12_content_editor"
    # Once both 16_mcq_generator & 12_content_editor have tried shortfall with exhausted reserves, stop loop
    sup.record_repair_attempt("19_pdf_qa:edition_story_shortfall", "16_mcq_generator", ["short"])
    sup.record_repair_attempt("19_pdf_qa:edition_story_shortfall", "12_content_editor", ["short"])
    assert sup._can_repair("19_pdf_qa:edition_story_shortfall") is False


def test_ai_router_groq_min_interval_and_backoff(monkeypatch):
    from pipeline import ai_router

    monkeypatch.setenv("ALP_MODEL_AUTO_DISCOVERY", "0")
    monkeypatch.setenv("GROQ_API_KEY", "fake_groq_key")
    provs = [p for p in ai_router._build_default_providers() if p.name == "groq"]
    assert len(provs) == 1
    assert provs[0].min_interval >= 0.5


# =============================================================================
# Phase 3: Monthly Legacy Content & Place-Term Strip Repair
# =============================================================================
def test_mcq_place_strip_prevents_in_to_and_dangling_hindi_postposition():
    from pipeline import mcq_builder as mb
    from pipeline import mcq_quality as mq

    stripped_en = mb._strip_term(
        "IEPFA and SEBI to Organize ‘Niveshak Shivir’ in Gujarat to Empower Investors",
        {"Gujarat"},
    )
    assert "in to " not in stripped_en.lower(), stripped_en
    assert not mq.DANGLING_PREP_RE.search(stripped_en), stripped_en

    stripped_hi = mb._strip_term(
        "IEPFA और SEBI गुजरात में ‘निवेशक शिविर’ आयोजित करेंगे",
        {"गुजरात"},
    )
    assert "SEBI में" not in stripped_hi, stripped_hi


def test_period_builder_rejects_defective_november_mcqs_and_cleans_truncated_hindi():
    from pipeline import period_builder as pb
    from pipeline.hindi_editor import audit_edition_hindi
    from pipeline.mcq_quality import quality_errors

    bad_agency_mcq = {
        "type": "llm-schema",
        "event_id": "a4504fb913199ff0",
        "question_en": "Which news agency reported the launch of the Agri Welfare Portal?",
        "question_hi": "एग्री वेलफ़ेयर पोर्टल के शुभारंभ की खबर किस समाचार एजेंसी ने दी?",
        "options": ["All India Radio", "The Hindu", "DD News", "Times of India", "India Today"],
        "options_hi": ["ऑल इंडिया रेडियो", "द हिन्दू", "डीडी न्यूज़", "टाइम्स ऑफ इंडिया", "इंडिया टुडे"],
        "correct": "A",
        "explanation_en": "Reported launch of Agri Welfare Portal for farmers across India.",
        "explanation_hi": "एग्री वेलफ़ेयर पोर्टल की शुरुआत किसानों के लिए की गई।",
    }
    bad_prep_mcq = {
        "type": "place-state",
        "event_id": "ev_niveshak",
        "question_en": 'Which State / Union Territory is associated with the following development: "IEPFA and SEBI to Organize ‘Niveshak Shivir’ in to Empower Investors"?',
        "question_hi": '"IEPFA और SEBI में ‘निवेशक शिविर’ आयोजित करेंगे" — यह किस राज्य से संबंधित है?',
        "options": ["Gujarat", "Maharashtra", "Bihar", "Kerala", "Punjab"],
        "options_hi": ["गुजरात", "महाराष्ट्र", "बिहार", "केरल", "पंजाब"],
        "correct": "A",
        "explanation_en": "SEBI and IEPFA organised investor camps in Gujarat.",
        "explanation_hi": "सेबी और आईईपीएफए ने गुजरात में निवेशक शिविर आयोजित किए।",
    }
    bad_dup_opt_mcq = {
        "type": "llm-schema",
        "event_id": "9442a77fdb10d598",
        "question_en": "Under which mission was Semicon 2.0 launched?",
        "question_hi": "सेमिकॉन 2.0 किस मिशन के तहत शुरू किया गया?",
        "options": ["IndiaAI", "Semicon India", "Digital India", "Make in India", "Skill India"],
        "options_hi": ["इंडियाएआई", "सेमिकॉन इंडिया", "डिजिटल इंडिया", "डीडी न्यूज.डी. न्यूज़", "स्किल इंडिया"],
        "correct": "B",
        "explanation_en": "Cabinet approved Semicon 2.0 under Semicon India.",
        "explanation_hi": "मंत्रिमंडल ने सेमिकॉन इंडिया के तहत मंजूरी दी।",
    }

    assert not pb._mcq_ok(bad_agency_mcq)
    assert not pb._mcq_ok(bad_prep_mcq)
    assert not pb._mcq_ok(bad_dup_opt_mcq)
    assert quality_errors(bad_agency_mcq)
    assert quality_errors(bad_prep_mcq)

    story_truncated = {
        "event_id": "ec1d3f17bb8cd771",
        "headline_en": "RBI 6-hour cyber incident reporting rule for non-bank PSOs",
        "headline_hi": "गैर-बैंक भुगतान प्रणाली ऑपरेटरों के लिए RBI का 6-घंटे रिपोर्टिंग नियम",
        "summary_en": "RBI mandated non-bank payment system operators to report cyber incidents within six hours.",
        "summary_hi": "प्रधान मंत्री ने भारतीय व्यवसायों से वैश्विक उपस्थिति का विस्तार करने का आग्रह किया, उद्योग को…",
        "detailed_explanation_hi": "RBI के हालिया व्यापक मास्टर दिशानिर्देश, जो गैर‑बैंक भुगतान प्रणाली ऑपरेटरों को ",
        "exam_fact_en": "RBI regulates non-bank payment system operators within six hours.",
        "exam_fact_hi": "भारतीय व्यवसायों से आग्रह किया, उद्योग को…",
        "summary_pairs": [{"en": "RBI mandated 6-hour reporting for PSOs.", "hi": "RBI ने PSO के लिए 6 घंटे की रिपोर्टिंग अनिवार्य की।"}],
    }
    qa = {}
    pb._attach_static_gk(story_truncated, {}, [], set(), set())
    for p in story_truncated.get("static_gk_pairs") or []:
        assert "उद्योग को…" not in str(p.get("hi") or "")

    hindi = pb.PeriodHindi((None, None))
    pb._sanitize_legacy_story_fields([story_truncated], hindi, qa)
    assert "उद्योग को…" not in story_truncated["summary_hi"]
    assert not story_truncated["detailed_explanation_hi"].endswith("ऑपरेटरों को")
    audit = audit_edition_hindi({"items": [story_truncated]}, [])
    assert audit["passed"] is True, audit


# =============================================================================
# Phase 4: Incomplete Hindi postposition rejection in MCQ schema & blank-summary pairs
# =============================================================================
def test_mcq_schema_rejects_incomplete_hindi_postposition_ending():
    from pipeline.mcq_schema import schema_errors

    m = {
        "question_en": "Which organisation operates PSLV rockets in India?",
        "question_hi": "भारत में PSLV रॉकेट का संचालन कौन करता है?",
        "options": ["ISRO", "DRDO", "IISc Bengaluru", "HAL", "BEL"],
        "options_hi": ["इसरो", "डीआरडीओ", "आईआईएससी बेंगलुरु", "एचएएल", "बीईएल"],
        "correct": "A",
        "explanation_en": "ISRO operates PSLV.",
        "explanation_hi": "यह सामान्य विज्ञान में विशेषज्ञता रखता है, नहीं अंतरिक्ष अन्वेषण में।",
        "explanation_pairs": [
            {"en": "ISRO operates PSLV.", "hi": "इसरो पीएसएलवी का संचालन करता है।"},
            {"en": "IISc focuses on research.", "hi": "यह सामान्य विज्ञान में विशेषज्ञता रखता है, नहीं अंतरिक्ष अन्वेषण में।"},
            {"en": "DRDO focuses on defence.", "hi": "डीआरडीओ रक्षा अनुसंधान पर केंद्रित है।"},
            {"en": "HAL builds aircraft.", "hi": "एचएएल विमान निर्माण करता है।"},
        ],
    }
    errs = schema_errors(m, "ISRO operates PSLV rockets in India.")
    assert any("incomplete Hindi explanation" in e for e in errs), errs
