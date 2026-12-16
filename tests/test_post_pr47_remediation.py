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


def test_monthly_legacy_hindi_retains_repairs_and_flags_unresolved_without_fabricating():
    from pipeline import period_builder as pb

    s_retained = {
        "event_id": "ev_ret",
        "headline_en": "RBI keeps repo rate unchanged at 6.5%",
        "headline_hi": "RBI ने रेपो दर 6.5% पर अपरिवर्तित रखी",
        "summary_en": "RBI Monetary Policy Committee kept the repo rate unchanged at 6.5 percent.",
        "summary_hi": "आरबीआई की मौद्रिक नीति समिति ने रेपो दर को 6.5 प्रतिशत पर अपरिवर्तित रखा।",
        "key_points_en": ["Repo rate remains 6.5%."],
        "key_points_hi": ["रेपो दर 6.5% पर बनी हुई है।"],
        "source": {"name": "PIB", "url": "https://pib.gov.in/ev_ret"},
        "source_url": "https://pib.gov.in/ev_ret",
        "source_name": "PIB",
        "summary_pairs": [{"en": "Repo rate remains 6.5%.", "hi": "रेपो दर 6.5% पर बनी हुई है।"}],
    }
    s_unres = {
        "event_id": "ev_unres",
        "headline_en": "SEBI issues new framework",
        "headline_hi": "सेबी ने नया ढांचा जारी किया",
        "summary_en": "SEBI issued a new framework for market intermediaries.",
        "summary_hi": "उद्योग को…",
        "key_points_en": ["Market intermediaries must comply."],
        "key_points_hi": ["बाज़ार मध्यस्थों को…"],
        "source": {"name": "SEBI", "url": "https://sebi.gov.in/ev_unres"},
        "source_url": "https://sebi.gov.in/ev_unres",
        "source_name": "SEBI",
        "summary_pairs": [],
    }
    qa = {}
    pb._sanitize_legacy_story_fields([s_retained, s_unres], pb.PeriodHindi((None, None)), qa)
    assert qa["legacy_hindi_retained"] >= 2
    assert qa["legacy_hindi_unresolved"] >= 2
    # Unresolved fields must not be counted as repaired or filled with fabricated Hindi
    assert s_unres["summary_hi"] == ""
    assert s_unres["key_points_hi"] == []
    assert "summary_hi" in s_unres["hindi_unresolved_fields"]
    assert s_unres["source_url"] == "https://sebi.gov.in/ev_unres"
    assert s_unres["source"]["name"] == "SEBI"


def test_monthly_missing_required_mcq_explanation_rejected_and_ai_disabled_not_approved(monkeypatch):
    from pipeline import period_builder as pb
    from pipeline.hindi_editor import audit_edition_hindi

    mcqs = [
        {
            "event_id": "ev_bad_expl",
            "question_en": "Which bank launched the scheme?",
            "question_hi": "यह योजना किस बैंक ने शुरू की?",
            "options": ["SBI", "RBI", "NABARD", "PNB", "BoB"],
            "options_hi": ["एसबीआई", "आरबीआई", "नाबार्ड", "पीएनबी", "बीओबी"],
            "correct": "A",
            "explanation_en": "SBI launched the scheme for farmers.",
            "explanation_hi": "किसानों के लिए…",
        }
    ]
    qa = {}
    pb._sanitize_legacy_mcqs(mcqs, qa)
    assert mcqs == []
    assert qa["rejected_mcqs"] == 1

    # Direct Hindi audit fails if explanation_en is present but explanation_hi is missing
    audit = audit_edition_hindi(
        {"items": []},
        [{"event_id": "m1", "question_en": "Q?", "question_hi": "प्र?", "explanation_en": "Because X.", "explanation_hi": ""}],
    )
    assert audit["passed"] is False
    assert audit["critical_count"] >= 1

    # AI-disabled dry-run build_period must NOT mark an incomplete edition as passed=True
    monkeypatch.setenv("DRY_RUN", "1")
    monkeypatch.setenv("AI_ROUTER_DISABLED", "1")
    editions = [
        {
            "date": f"2026-11-{d:02d}",
            "content": {
                "items": [
                    {
                        "event_id": f"ev_{d}",
                        "headline_en": f"Government approves agriculture mission {d} with verified outlay",
                        "headline_hi": f"सरकार ने कृषि मिशन {d} को मंजूरी दी",
                        "summary_en": f"Cabinet approved agriculture mission {d} with Rs 500 crore outlay.",
                        "summary_hi": "उद्योग को…",
                        "key_points_en": [f"Mission {d} allocates Rs 500 crore for irrigation."],
                        "key_points_hi": ["सिंचाई के लिए…"],
                        "source": {"name": "PIB", "url": f"https://pib.gov.in/{d}"},
                        "source_url": f"https://pib.gov.in/{d}",
                        "source_name": "PIB",
                        "is_verified": True,
                        "verification_passed": True,
                    }
                ]
            },
            "mcqs": [],
        }
        for d in range(1, 3)
    ]
    # Use a single edition with minimum days=1 patched for quick unit test
    monkeypatch.setitem(pb.SETTINGS["monthly"], "min_days", 1)
    out = pb.build_period("monthly", "2026-12-02", editions[:1], ["2026-11-01"])
    assert out["content"]["period_qa"]["passed"] is False
    assert out["content"]["period_qa"]["edition_hindi_audit"]["passed"] is False


# =============================================================================
# Phase 5: Direct PDF-Rendering Layout Regression Tests
# =============================================================================
def _sample_daily_story_and_mcq(idx: int):
    eid = f"ev_pdf_{idx}"
    item = {
        "event_id": eid,
        "category": "Economy & Banking",
        "headline_en": f"Reserve Bank announces digital payment framework phase {idx}",
        "headline_hi": f"भारतीय रिज़र्व बैंक ने डिजिटल भुगतान ढांचा चरण {idx} की घोषणा की",
        "summary_en": (
            f"The Reserve Bank of India introduced phase {idx} of the digital payment framework "
            "to strengthen cyber resilience across non-bank payment operators in India."
        ),
        "summary_hi": (
            f"भारतीय रिज़र्व बैंक ने देश में गैर-बैंक भुगतान प्रणाली ऑपरेटरों की साइबर सुरक्षा को "
            f"मजबूत करने के लिए डिजिटल भुगतान ढांचा चरण {idx} की घोषणा आधिकारिक रूप से में। "
            "यह नियम सभी पंजीकृत संस्थाओं पर लागू होगा।"
        ),
        "key_points_en": [
            f"Phase {idx} mandates six-hour cyber incident reporting to RBI.",
            "Non-bank payment operators must maintain quarterly audit logs.",
        ],
        "key_points_hi": [
            f"चरण {idx} के अंतर्गत छह घंटे में साइबर घटना की रिपोर्ट करना अनिवार्य है।",
            "गैर-बैंक भुगतान ऑपरेटरों को त्रैमासिक ऑडिट लॉग बनाए रखना होगा।",
        ],
        "detailed_explanation_en": (
            f"Under phase {idx}, payment system operators regulated by RBI must report major "
            "operational disruptions within six hours to protect retail digital transactions."
        ),
        "detailed_explanation_hi": (
            f"चरण {idx} के तहत आरबीआई द्वारा विनियमित भुगतान प्रणाली ऑपरेटरों को प्रमुख "
            "परिचालन बाधाओं की सूचना छह घंटे के भीतर देनी होगी ताकि खुदरा डिजिटल लेनदेन सुरक्षित रहें।"
        ),
        "static_gk_pairs": [
            {"en": "Regulator – Reserve Bank of India (RBI)", "hi": "नियामक – भारतीय रिज़र्व बैंक (RBI)"},
            {"en": "RBI Headquarters – Mumbai, Maharashtra", "hi": "आरबीआई मुख्यालय – मुंबई, महाराष्ट्र"},
            {"en": "Established – 1 April 1935", "hi": "स्थापना – 1 अप्रैल 1935"},
        ],
        "source": {"name": "PIB", "url": f"https://pib.gov.in/{eid}"},
        "source_url": f"https://pib.gov.in/{eid}",
        "source_name": "PIB",
    }
    mcq = {
        "q_num": idx,
        "event_id": eid,
        "question_en": f"Which institution issued phase {idx} of the digital payment cyber framework?",
        "question_hi": f"डिजिटल भुगतान साइबर ढांचा चरण {idx} किस संस्था ने जारी किया?",
        "options": ["Reserve Bank of India", "SEBI", "NABARD", "SIDBI", "NPCI"],
        "options_hi": ["भारतीय रिज़र्व बैंक", "सेबी", "नाबार्ड", "सिडबी", "एनपीसीआई"],
        "correct": "A",
        "explanation_en": item["detailed_explanation_en"],
        "explanation_hi": item["detailed_explanation_hi"],
        "static_gk": [
            {"label_en": "Regulator", "value_en": "Reserve Bank of India", "label_hi": "नियामक", "value_hi": "भारतीय रिज़र्व बैंक"},
            {"label_en": "Headquarters", "value_en": "Mumbai", "label_hi": "मुख्यालय", "value_hi": "मुंबई"},
        ],
    }
    return item, mcq


def test_pdf_render_hindi_postposition_no_widow_line_and_static_gk_attached(tmp_path):
    import re
    import importlib
    from src.generate_pdf import (
        FS_BODY, FS_CHAPTER, FS_QUESTION, FS_QUICK_BITE, FS_TABLE, PDF_FONT_SCALE, generate_pdf,
    )

    qa_mod = importlib.import_module("agents.19_pdf_qa")
    assert qa_mod.MIN_PAGES == 15
    assert qa_mod.MAX_PAGES == 45
    assert qa_mod.SUBSTANTIVE_CHARS == 600
    assert qa_mod.NEAR_EMPTY_CHARS == 260
    assert (FS_CHAPTER, FS_QUESTION, FS_BODY, FS_TABLE, FS_QUICK_BITE, PDF_FONT_SCALE) == (
        21.75, 21.0, 16.88, 15.0, 15.75, 1.0
    )

    items, mcqs = [], []
    for i in range(1, 5):
        it, m = _sample_daily_story_and_mcq(i)
        items.append(it)
        mcqs.append(m)

    out_pdf = tmp_path / "daily_layout_test.pdf"
    content = {
        "job": {"id": "daily_2026-12-15", "type": "daily", "date": "2026-12-15"},
        "items": items,
        "quick_bites": [],
    }
    rendered = Path(generate_pdf(content, mcqs, output_path=str(out_pdf), date_str="2026-12-15"))
    assert rendered.exists() and rendered.stat().st_size > 10_000

    doc = qa_mod.open_pdf_document(rendered)
    try:
        widow_re = re.compile(r"^\s*(में|को|से|पर|के|का|की|ने|द्वारा)[।!?]*\s*$")
        for page in doc:
            assert abs(float(page.rect.width) - 595.28) <= 2.5
            assert abs(float(page.rect.height) - 841.89) <= 2.5
            txt = page.get_text("text") or ""
            lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
            for ln in lines:
                assert not widow_re.match(ln), f"Standalone Hindi postposition widow line: {ln!r}"
            # Static GK heading must never be orphaned as the very last non-footer line on a page
            body_lines = [ln for ln in lines if "AGRI LEARNING POINT" not in ln and not ln.startswith("Page ")]
            if body_lines:
                assert not body_lines[-1].startswith("Static GK ("), f"Orphan Static GK heading on page: {body_lines[-3:]}"
    finally:
        doc.close()


def test_pdf_render_monthly_tail_blocks_and_oneliners_clean_pagination(tmp_path):
    import importlib
    from src.generate_pdf import generate_pdf

    qa_mod = importlib.import_module("agents.19_pdf_qa")
    items, mcqs = [], []
    for i in range(1, 4):
        it, m = _sample_daily_story_and_mcq(i)
        it["summary_pairs"] = [
            {"en": it["summary_en"], "hi": it["summary_hi"]},
        ]
        items.append(it)
        mcqs.append(m)

    content = {
        "job": {
            "id": "monthly_2026-12-02",
            "type": "monthly",
            "date": "2026-12-02",
            "date_display": "November 2026",
            "period_start": "2026-11-01",
            "period_end": "2026-11-30",
        },
        "edition_title": "Monthly Current Affairs November 2026",
        "items": items,
        "one_liners": [
            {
                "text_en": f"Key November 2026 competitive exam update {k} released by PIB.",
                "text_hi": f"पीआईबी द्वारा जारी नवंबर 2026 प्रतियोगी परीक्षा अपडेट {k}।",
            }
            for k in range(1, 7)
        ],
        "agri_corner": {"items": []},
        "quick_tables": [
            {
                "title_en": "Important Regulatory Updates",
                "title_hi": "महत्वपूर्ण नियामक अद्यतन",
                "rows": [["RBI", "6-hour cyber reporting"], ["SEBI", "Investor camp framework"]],
            }
        ],
    }
    out_pdf = tmp_path / "monthly_layout_test.pdf"
    rendered = Path(generate_pdf(content, mcqs, output_path=str(out_pdf), date_str="2026-12-02"))
    assert rendered.exists() and rendered.stat().st_size > 10_000

    doc = qa_mod.open_pdf_document(rendered)
    try:
        page_texts = []
        for page in doc:
            assert abs(float(page.rect.width) - 595.28) <= 2.5
            assert abs(float(page.rect.height) - 841.89) <= 2.5
            page_texts.append((page.get_text("text") or "").strip())
        # No interior page should be blank/near-empty
        for idx, txt in enumerate(page_texts[:-1], 1):
            assert len(txt) >= 80, f"Near-empty interior monthly page {idx}: {txt!r}"
        # IMPORTANT ONE-LINERS heading must not sit alone without at least one numbered bullet
        for idx, txt in enumerate(page_texts, 1):
            if "IMPORTANT ONE-LINERS" in txt:
                assert "1." in txt, f"Orphan IMPORTANT ONE-LINERS heading on page {idx}"
    finally:
        doc.close()


def test_stage19_dangling_check_allows_cross_page_wrap_but_rejects_real_dangling(tmp_path):
    import importlib
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    from src.generate_pdf import FONT_SEMI

    qa_mod = importlib.import_module("agents.19_pdf_qa")

    def _run_rendered_2page(name: str, p1_line: str, p2_line: str):
        pdf_path = tmp_path / name
        c = canvas.Canvas(str(pdf_path), pagesize=A4)
        c.setFont(FONT_SEMI, 12)
        c.drawString(40, 800, "Story 1: Test bilingual verification fixture.")
        c.drawString(40, 120, p1_line)
        c.drawString(40, 40, "AGRI LEARNING POINT  |  MONTHLY CURRENT AFFAIRS")
        c.drawString(40, 26, "Page 1 of 2")
        c.showPage()
        c.setFont(FONT_SEMI, 12)
        c.drawString(40, 780, p2_line)
        c.drawString(40, 40, "AGRI LEARNING POINT  |  MONTHLY CURRENT AFFAIRS")
        c.drawString(40, 26, "Page 2 of 2")
        c.showPage()
        c.save()
        doc = qa_mod.open_pdf_document(pdf_path)
        txt = "\n".join((p.get_text("text") or "") for p in doc)
        doc.close()
        rep = qa_mod.QAReport(pdf_path=str(pdf_path), checked_at="2026-12-16T00:00:00Z")
        qa_mod._check_truncated_dangling_sentences(txt, rep)
        return [i.code for i in rep.issues]

    # A. Split wrap across footer chrome ("... वर्तमान और" -> "पूर्व सुरक्षा...") must pass
    assert "truncated_dangling_sentence" not in _run_rendered_2page(
        "a_split_wrap.pdf",
        "रिपोर्ट ने कहा, जिसमें एशिया, यूएस और यूरोप के वर्तमान और",
        "पूर्व सुरक्षा एवं खुफिया अधिकारियों के बयानों का हवाला दिया गया है।",
    )
    # B. Clean complete sentence before footer chrome + new section must pass
    assert "truncated_dangling_sentence" not in _run_rendered_2page(
        "b_clean_end.pdf",
        "सरकार ने यह कार्य समय पर पूरा किया।",
        "Static GK | स्थैतिक सामान्य ज्ञान",
    )
    # C. Incomplete "... वर्तमान और" followed by footer chrome + unrelated section must fail
    assert "truncated_dangling_sentence" in _run_rendered_2page(
        "c_incomplete.pdf",
        "रिपोर्ट ने कहा, जिसमें एशिया, यूएस और यूरोप के वर्तमान और",
        "Static GK | स्थैतिक सामान्य ज्ञान",
    )
    # D. Cross-page "... किसानों के" -> "लिए नई योजना शुरू की।" passes; D2 "के\nलिए।" still blocks
    assert "truncated_dangling_sentence" not in _run_rendered_2page(
        "d_ke_lie_cont.pdf",
        "सरकार ने किसानों के",
        "लिए नई योजना शुरू की।",
    )
    assert "truncated_dangling_sentence" in _run_rendered_2page(
        "d_ke_lie_stub.pdf",
        "सरकार ने किसानों के",
        "लिए।",
    )
    # E. Adversarial incomplete "... किसानों के" with no valid continuation must fail
    assert "truncated_dangling_sentence" in _run_rendered_2page(
        "e_incomplete_ke.pdf",
        "सरकार ने किसानों के",
        "Static GK | स्थैतिक सामान्य ज्ञान",
    )
