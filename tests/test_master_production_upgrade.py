# -*- coding: utf-8 -*-
"""Comprehensive regression tests for the Master Production Upgrade (Phases 1-15)."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_qa19():
    name = "qa19_master_upgrade_test"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, str(ROOT / "agents" / "19_pdf_qa.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


# =============================================================================
# Phase 1: All-Exam Categories & Transparent Coverage Scoring
# =============================================================================
def test_all_exam_subcategories_tags_and_noise_exclusions():
    from pipeline.collector import classify_category_with_confidence, exam_tags_for, infer_subcategory
    from pipeline.exam_relevance import boost, drop_reason, exam_coverage_breakdown

    assert infer_subcategory("ISRO launches PSLV satellite with quantum payload") == "Space, ISRO and Important Missions"
    assert infer_subcategory("Supreme Court Constitution Bench delivers electoral verdict") == "Governance, Judiciary and Important Legal Developments"
    assert infer_subcategory("UP Cabinet approves scheme in Lucknow") == "State Current Affairs"

    cls = classify_category_with_confidence("RBI keeps repo rate steady at 5.25%; NABARD backs rural credit")
    assert "Banking/Insurance" in cls["exam_tags"]
    assert "NABARD/FCI/AFO/AGTA/ICAR" in cls["exam_tags"]
    assert "UPSC/State PCS" in exam_tags_for("Union Cabinet approves treaty ratification")

    polity_item = {"headline_en": "Supreme Court Constitution Bench upholds Election Commission independence", "importance_score": 60}
    assert boost(polity_item) >= 15
    cov = exam_coverage_breakdown(polity_item)
    assert cov["streams"]["upsc_pcs"] is True

    # Corporate board chatter with no exam value is dropped cleanly
    noise = {"headline_en": "Shriram Properties appoints Adimoolam as Independent Director on its board", "raw_facts": ""}
    assert drop_reason(noise) != ""


# =============================================================================
# Phase 2: Source Hierarchy & Mandatory Contradiction Detection (Dec 13 Cases)
# =============================================================================
def test_source_hierarchy_tiers():
    from pipeline.fact_consistency import classify_source_tier

    assert classify_source_tier({"source_url": "https://www.pib.gov.in/PressReleasePage.aspx?PRID=1"}) == "tier1"
    assert classify_source_tier({"source_url": "https://www.rbi.org.in/Scripts/BS_PressReleaseDisplay.aspx"}) == "tier1"
    assert classify_source_tier({"source_url": "https://www.thehindu.com/news/national/test.ece"}) == "tier2"
    assert classify_source_tier({"source_url": "https://unknown-blog.example/post"}) == "tier3"


def test_dec13_rbi_rate_contradiction_vs_qualified_forecast():
    from pipeline.fact_consistency import detect_story_contradictions

    bad_rbi = {
        "headline_en": "RBI keeps repo rate unchanged at 5.25%",
        "summary_en": "The RBI kept the repo rate at 6% in its latest decision.",
    }
    issues_bad = detect_story_contradictions(bad_rbi)
    assert any(i["code"] == "conflicting_policy_rates" and i["severity"] == "error" for i in issues_bad)

    good_rbi = {
        "headline_en": "RBI likely to hold rates, rupee may strengthen to 90-92: SBI Research",
        "summary_en": "RBI kept the repo rate unchanged at 5.25%, while SBI Research forecasts retail inflation at 5.3%.",
    }
    issues_good = detect_story_contradictions(good_rbi)
    assert not any(i["severity"] == "error" for i in issues_good)


def test_dec13_raw_sugar_deadlines_qualified_vs_unqualified():
    from pipeline.fact_consistency import detect_story_contradictions

    bad_sugar = {
        "headline_en": "Govt allows duty-free raw sugar imports until July 2027",
        "summary_en": "Notification mentions March 31, 2027 as well as July 2027.",
    }
    issues_bad = detect_story_contradictions(bad_sugar)
    assert any(i["code"] == "unqualified_conflicting_dates" and i["severity"] == "error" for i in issues_bad)

    good_sugar = {
        "headline_en": "Govt allows duty-free raw sugar imports without volume cap until July 2027",
        "summary_en": "The TRQ registration certificate deadline was extended to March 31, 2027, while permitted imports remain valid without volume caps until July 2027.",
    }
    issues_good = detect_story_contradictions(good_sugar)
    assert not any(i["code"] == "unqualified_conflicting_dates" for i in issues_good)


def test_dec13_pm_surya_ghar_ministry_and_cm_kamal_static_gk():
    from pipeline.fact_consistency import detect_story_contradictions
    from pipeline.mcq_examiner import examine_mcq

    surya_item = {
        "headline_en": "Rooftop solar installed at 72 lakh households under PM Surya Ghar Muft Bijli Yojana",
        "summary_en": "Union Minister Pralhad Joshi highlighted progress under PM Surya Ghar Muft Bijli Yojana.",
    }
    wrong_mcq = {
        "event_id": "surya1",
        "question_en": "Which ministry implements PM Surya Ghar Muft Bijli Yojana?",
        "question_hi": "पीएम सूर्य घर मुफ्त बिजली योजना कौन सा मंत्रालय लागू करता है?",
        "options": ["Ministry of Power", "MNRE", "NITI Aayog", "Finance Ministry", "Agriculture Ministry"],
        "correct": "A",
        "explanation_en": "The Ministry of Power is responsible for implementing the scheme.",
        "explanation_hi": "इसे मंत्रालय ऊर्जा (मिनिस्ट्री ऑफ़ पावर) लागू करता है।",
    }
    verdict = examine_mcq(wrong_mcq, surya_item, blind_verify=False)
    assert verdict["passed"] is False
    assert any("MNRE" in c for c in verdict["critical_errors"])

    bad_kamal = {
        "headline_en": "UP Cabinet approves CM Kamal Yojana for women empowerment",
        "summary_en": "CM Kamal Yojana targets 3 crore women beneficiaries in FY 2026-27 out of the state's 12.5 crore women total population.",
        "static_gk_pairs": [("Approved project", "6.88 MW data centre in Lucknow")],
    }
    issues_ck = detect_story_contradictions(bad_kamal)
    assert any(i["code"] == "unrelated_static_gk_attached" and i["severity"] == "error" for i in issues_ck)
    assert not any(i["code"] == "conflicting_beneficiary_counts" for i in issues_ck)


def test_dec13_nabard_aiib_org_pool_skips_ambiguous_stem():
    from pipeline.mcq_builder import org_pool_mcq

    item = {
        "event_id": "nabard_aiib_1",
        "headline_en": "NABARD and AIIB Inks USD 200 Million Loan Agreement to Power India's Green Transition",
        "headline_hi": "नाबार्ड और एआईआईबी ने भारत के ग्रीन ट्रांज़िशन को सशक्त बनाने के लिए USD 200 मिलियन ऋण समझौता किया",
        "summary_en": "NABARD and AIIB signed a USD 200 million agreement.",
        "summary_hi": "नाबार्ड और एआईआईबी ने 200 मिलियन डॉलर के ऋण समझौते पर हस्ताक्षर किए।",
        "key_points_en": ["NABARD and AIIB partnered on green transition lending."],
        "key_points_hi": ["नाबार्ड और एआईआईबी ने हरित संक्रमण ऋण पर साझेदारी की।"],
    }
    assert org_pool_mcq(item, item["summary_en"]) is None


# =============================================================================
# Phase 3, 6 & 7: Hindi Terminology, Quick Bites Repeat Removal & Dedup
# =============================================================================
def test_hindi_terminology_and_cross_section_dedup():
    from pipeline import auto_sections, hindi_editor

    fixed = hindi_editor.edit_hindi_text(
        "विदेशी व्यापार महादेशमुख ने कच्चे शक्कर पर अधिकारिक निर्णय को दिशा में धकेल दिया।"
    )
    assert "विदेश व्यापार महानिदेशालय" in fixed
    assert "कच्ची चीनी" in fixed
    assert "आधिकारिक" in fixed
    assert "दिशा में प्रयास" in fixed

    # two_line_text must not duplicate the same sentence twice inside one Quick Bite
    dup_qb_item = {
        "headline_en": "Cabinet approves Sagarmala 2.0 with ₹8,872 crore outlay.",
        "raw_facts": "The Union Cabinet approved Sagarmala 2.0 with an outlay of ₹8,872 crore today.",
    }
    txt = auto_sections.two_line_text(dup_qb_item, limit=165)
    assert txt.count("Sagarmala") == 1

    content = {
        "items": [{"event_id": "e1", "headline_en": "RBI keeps repo rate unchanged at 5.25%"}],
        "quick_bites": [
            {"event_id": "e1", "en": "RBI keeps repo rate unchanged at 5.25%.", "hi": "आरबीआई ने रेपो दर स्थिर रखी।"},
            {"event_id": "e2", "en": "ISRO launches coastal oceanography satellite.", "hi": "इसरो ने उपग्रह लॉन्च किया।"},
        ],
        "agri_corner": {"items": [
            {"event_id": "e3", "en": "RBI keeps repo rate unchanged at 5.25%.", "hi": "आरबीआई..."},
            {"event_id": "e4", "en": "ICAR releases drought-tolerant wheat variety.", "hi": "आईसीएआर ने गेहूं किस्म जारी की।"},
        ]},
        "one_liners": [
            {"en": "ISRO launches coastal oceanography satellite."},
            {"en": "ISRO launches coastal oceanography satellite today."},
        ],
    }
    stats = auto_sections.dedupe_sections_against_main(content)
    assert stats["quick_bites"] == 1
    assert len(content["quick_bites"]) == 1
    assert stats["agri_corner"] == 1
    assert stats["one_liners"] == 1


# =============================================================================
# Phase 5 & 12: Cover Redesign, Metadata, All-Page Visual QA & Release Gate
# =============================================================================
def test_pdf_metadata_cover_all_page_visual_qa_and_qa_contradictions(tmp_path):
    from src import generate_pdf as gp
    from pipeline.pdf_visual_qa import inspect_pdf_visuals

    qa = _load_qa19()
    content = {
        "job": {"id": "daily_2026-12-13", "date_display": "13 December 2026"},
        "items": [
            {
                "event_id": "e1",
                "category": "Economy",
                "subcategory": "Economy, Banking and Finance",
                "headline_en": "RBI keeps repo rate steady at 5.25%",
                "headline_hi": "आरबीआई ने रेपो दर को 5.25% पर स्थिर रखा",
                "summary_en": "Reserve Bank of India kept its policy repo rate at 5.25 percent.",
                "summary_hi": "भारतीय रिज़र्व बैंक ने नीतिगत रेपो दर को 5.25 प्रतिशत पर स्थिर रखा।",
                "key_points_en": ["The Monetary Policy Committee maintained a neutral stance."],
                "key_points_hi": ["मौद्रिक नीति समिति ने तटस्थ रुख बनाए रखा।"],
                "source_name": "RBI",
            }
        ],
    }
    mcqs = [
        {
            "event_id": "e1",
            "question_en": "How many members comprise the RBI Monetary Policy Committee?",
            "question_hi": "आरबीआई की मौद्रिक नीति समिति में कितने सदस्य होते हैं?",
            "options": ["4", "5", "6", "7", "8"],
            "correct": "C",
            "explanation_en": "The MPC consists of six members equally split between RBI and government nominees.",
            "explanation_hi": "मौद्रिक नीति समिति में छह सदस्य होते हैं।",
        }
    ]
    out_pdf = tmp_path / "daily_2026-12-13.pdf"
    gp.generate_pdf(content, mcqs, output_path=str(out_pdf), date_str="2026-12-13")
    assert out_pdf.is_file()

    doc = qa.open_pdf_document(out_pdf)
    try:
        text = qa.extract_text(doc)
        assert "UNIVERSAL EXAM EDITION" in text or "All Competitive Exams" in text
        meta = getattr(doc, "metadata", {}) or {}
        assert "Agri Learning Point" in (meta.get("author") or "")
        assert "13 December 2026" in (meta.get("title") or "")
    finally:
        doc.close()

    vis = inspect_pdf_visuals(out_pdf, preview_dir=tmp_path / "previews", dpi=90)
    assert vis["available"] is True
    assert vis["pages_rendered"] >= 2
    assert vis["blank_visual_pages"] == []
    assert Path(vis["contact_sheet_path"]).is_file()

    rep = qa.QAReport(out_pdf.name)
    qa.check_story_contradictions(
        rep,
        [{"event_id": "sg1", "headline_en": "PM Surya Ghar achieves 72 lakh installations", "summary_en": "Implemented by Ministry of Power"}],
        [],
    )
    assert any(i.code == "factual_contradiction" and i.severity == "error" for i in rep.issues)


# =============================================================================
# Phase 9, 10, 13 & 14: Period Date Boundaries, Leap Year, Watchdog & Health
# =============================================================================
@pytest.mark.parametrize("job_date,exp_start,exp_end", [
    ("2024-03-01", "2024-02-01", "2024-02-29"),  # leap year February
    ("2026-03-01", "2026-02-01", "2026-02-28"),  # non-leap year February
    ("2027-01-01", "2026-12-01", "2026-12-31"),  # year boundary Dec -> Jan
    ("2026-05-01", "2026-04-01", "2026-04-30"),  # 30-day month
])
def test_monthly_calendar_boundaries_and_weekly_mon_sun(job_date, exp_start, exp_end):
    from pipeline.windows import collect_window

    s, e = collect_window("monthly", job_date)
    assert s.date().isoformat() == exp_start
    assert e.date().isoformat() == exp_end

    ws, we = collect_window("weekly", "2026-12-13")
    assert ws.date().isoformat() == "2026-12-07"  # Monday
    assert we.date().isoformat() == "2026-12-13"  # Sunday


def test_watchdog_missing_edition_and_health_by_type(tmp_path, monkeypatch):
    import main as main_mod
    from scripts.production_health_report import collect_production_health

    (tmp_path / "state" / "locks").mkdir(parents=True)
    jobs_path = tmp_path / "state" / "jobs.json"
    jobs_path.write_text(json.dumps({
        "daily_2026-12-11": {"job_type": "daily", "status": "success", "updated_at": "2026-12-11T06:00:00+00:00"},
    }), encoding="utf-8")
    (tmp_path / "state" / "published_events.json").write_text(json.dumps({
        "records": {"k1": {"job_id": "daily_2026-12-11", "status": "success", "file_sha256": "abc"}}
    }), encoding="utf-8")
    (tmp_path / "state" / "pin_verification.json").write_text(json.dumps({
        "records": {"p1": {"job_id": "daily_2026-12-11", "status": "verified"}}
    }), encoding="utf-8")

    health = collect_production_health(tmp_path)
    assert health["edition_health_by_type"]["daily"]["last_successful_edition"] == "daily_2026-12-11"
    assert health["edition_health_by_type"]["daily"]["telegram_verified"] is True
    assert health["edition_health_by_type"]["weekly"]["last_successful_edition"] is None

    monkeypatch.setattr(main_mod, "ROOT", tmp_path)
    monkeypatch.setattr(main_mod, "JOBS_STATE_PATH", jobs_path)
    monkeypatch.setenv("ALP_WATCHDOG_CHECK_MISSING", "0")
    assert main_mod.watchdog() == 0
    monkeypatch.setenv("ALP_WATCHDOG_CHECK_MISSING", "1")
    rc = main_mod.watchdog()
    plan = json.loads((tmp_path / "recovery_plan.json").read_text(encoding="utf-8"))
    # Whenever current IST clock is >= 07:00, missing today's daily job is flagged for retry
    assert rc in (0, 1)
    assert "missing_expected" in plan


def test_tenure_date_span_not_flagged_as_conflicting_deadlines():
    from pipeline.fact_consistency import detect_story_contradictions

    item = {
        "headline_en": "IAS officer Shyam Lal Poonia’s central deputation extended till Dec 2027",
        "detailed_explanation_en": (
            "The Appointments Committee of the Cabinet approved a one-year extension. "
            "The extended tenure runs from 8 December 2026 through 7 December 2027—or until further orders."
        ),
    }
    codes = {i["code"] for i in detect_story_contradictions(item)}
    assert "unqualified_conflicting_dates" not in codes


def test_period_builder_excludes_legacy_contradictory_items_and_mcqs():
    from pipeline import period_builder as pb

    editions = [{
        "date": "2026-12-13",
        "content": {
            "items": [{
                "event_id": "bad_sg",
                "headline_en": "PM Surya Ghar Muft Bijli Yojana crosses 72 lakh installations",
                "headline_hi": "पीएम सूर्य घर मुफ्त बिजली योजना 72 लाख घरों तक पहुँची",
                "summary_en": "Ministry of Power implements rooftop solar under PM Surya Ghar.",
                "summary_hi": "मंत्रालय ऊर्जा पीएम सूर्य घर योजना लागू करता है।",
                "needs_review": False,
                "verification_passed": True,
            }, {
                "event_id": "good_rbi",
                "headline_en": "RBI retains repo rate at 5.25% in policy review",
                "headline_hi": "आरबीआई ने नीतिगत समीक्षा में रेपो दर 5.25% पर स्थिर रखी",
                "summary_en": "The RBI held the repo rate steady at 5.25% in its December policy review.",
                "summary_hi": "आरबीआई ने दिसंबर नीतिगत समीक्षा में रेपो दर 5.25% पर स्थिर रखी।",
                "needs_review": False,
                "verification_passed": True,
            }],
        },
        "mcqs": [],
    }]
    ranked, stats = pb.collect_verified(editions, ("2026-12-07", "2026-12-13"))
    ids = [r["event_id"] for r in ranked]
    assert "good_rbi" in ids
    assert "bad_sg" not in ids
    assert stats.get("contradiction_dropped", 0) == 1


def test_stage19_allows_five_option_bilingual_rupee_line_and_catches_dangling():
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location("qa19_u", ROOT / "agents/19_pdf_qa.py")
    qa19 = importlib.util.module_from_spec(spec)
    sys.modules["qa19_u"] = qa19
    spec.loader.exec_module(qa19)

    r_ok = qa19.QAReport("sample.pdf")
    qa19._check_truncated_dangling_sentences(
        "E) ₹3 lakh per family per year / प्रति परिवार प्रति वर्ष 3 लाख रुपये\n"
        "kh per family per year / प्रति परिवार प्रति वर्ष 3 लाख रुपये\n",
        r_ok,
    )
    assert not any(i.code == "truncated_dangling_sentence" for i in r_ok.issues)

    r_bad = qa19.QAReport("sample.pdf")
    qa19._check_truncated_dangling_sentences("घरेलू मूल्य वृद्धि को बढ़ावा देने के लिए 62,500 करोड़ रुपये", r_bad)
    assert any(i.code == "truncated_dangling_sentence" for i in r_bad.issues)


def test_supervisor_routes_period_factual_contradictions_to_period_editor():
    from pipeline.supervisor import MasterSupervisor

    qa_payload = {"issues": [{"severity": "error", "code": "factual_contradiction"}]}
    sup_w = MasterSupervisor.__new__(MasterSupervisor)
    sup_w.job_id = "weekly_2026-12-13"
    assert sup_w._infer_qa_repair_target(qa_payload) == "20_weekly_editor"

    sup_m = MasterSupervisor.__new__(MasterSupervisor)
    sup_m.job_id = "monthly_2026-12-01"
    assert sup_m._infer_qa_repair_target(qa_payload) == "21_monthly_editor"

    sup_d = MasterSupervisor.__new__(MasterSupervisor)
    sup_d.job_id = "daily_2026-12-13"
    assert sup_d._infer_qa_repair_target(qa_payload) == "16_mcq_generator"

    for wf in (".github/workflows/weekly.yml", ".github/workflows/monthly.yml"):
        raw = (ROOT / wf).read_text(encoding="utf-8")
        assert "reset:" in raw and "--reset" in raw


def test_agent_inventory_and_loop_prevention_locks():
    import config.workflow as wf_cfg
    from pipeline import self_improvement as si

    assert si.SELF_MODIFY_PROMPTS is False
    with pytest.raises(RuntimeError, match="blocked"):
        si.assert_no_self_modification(ROOT / "main.py")

    retired = wf_cfg.AGENT_INVENTORY["retired_from_autonomous_loop"]
    assert "03_news_collection" in retired
    assert "25_auto_healer" in retired
    auto_heal_yml = (ROOT / ".github" / "workflows" / "auto-heal.yml").read_text(encoding="utf-8")
    assert "workflow_run:" not in auto_heal_yml
    watchdog_yml = (ROOT / ".github" / "workflows" / "watchdog.yml").read_text(encoding="utf-8")
    assert "*/5 * * * *" not in watchdog_yml


def test_selection_funnel_report_max_20_and_universal_ranking(tmp_path, monkeypatch):
    import importlib.util
    from pipeline import state
    from pipeline.story_registry import CanonicalStoryRegistry

    scored_dir = tmp_path / "data" / "scored"
    selected_dir = tmp_path / "data" / "selected"
    monkeypatch.setattr(state, "SCORED_DIR", scored_dir)
    monkeypatch.setattr(state, "SELECTED_DIR", selected_dir)

    orgs = [
        "ISRO", "SEBI", "ICAR", "DRDO", "NPCI", "NHAI", "SIDBI", "EXIM Bank",
        "Election Commission", "Supreme Court", "NITI Aayog", "CBI", "TRAI",
        "IRDAI", "PFRDA", "NABARD", "APEDA", "FSSAI", "CBSE", "AICTE",
        "IMD", "ISFR", "CAG", "NTPC", "UIDAI", "BSF",
    ]
    topics = [
        "satellite oceanography launch", "green bond disclosure framework", "drought-tolerant wheat cultivar",
        "hypersonic propulsion trial", "UPI cross-border settlement corridor", "expressway tolling modernization",
        "MSME credit guarantee expansion", "export trade finance facility", "electoral roll digitization portal",
        "constitutional bench federal ruling", "state innovation readiness index", "economic cyber forensic wing",
        "telecom spectrum auction framework", "health insurance grievance charter", "pension portability gateway",
        "rural warehouse infrastructure fund", "organic spice export certification", "fortified food labeling rules",
        "board competency assessment reform", "engineering AI lab fellowship", "monsoon doppler radar grid",
        "forest canopy satellite audit", "public procurement audit standard", "solar thermal storage project",
        "offline identity verification SDK", "coastal border surveillance grid",
    ]
    items = [{
        "event_id": f"ev_{i}",
        "headline_en": f"{orgs[i]} announces {topics[i]} with ₹{100 + i * 17} crore outlay",
        "headline_hi": f"{orgs[i]} ने ₹{100 + i * 17} करोड़ योजना की घोषणा की",
        "category": ["Banking & Finance", "Polity & Governance", "Science & Technology", "Agriculture", "National"][i % 5],
        "importance_score": 80 - i,
        "student_relevance": 90 - i,
        "source_tier": "tier1",
    } for i in range(26)]
    job_id = "daily_2026-12-14"
    state.write_json_atomic(state.data_path(scored_dir, job_id), {"items": items})

    spec = importlib.util.spec_from_file_location("a10_u", ROOT / "agents/10_final_news_selection.py")
    a10 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(a10)
    monkeypatch.setenv("ALP_ALLOW_REPEATS", "1")
    ctx = {}
    a10.Agent(job_id, "daily", ctx).run()
    assert 15 <= ctx["selected_count"] <= 20

    funnel = json.loads((tmp_path / "logs" / "selection" / f"{job_id}_funnel_report.json").read_text(encoding="utf-8"))
    assert funnel["candidates_in"] == 26
    assert funnel["selected_count"] == ctx["selected_count"]

    reg = CanonicalStoryRegistry([
        {"event_id": "nat1", "category": "National", "headline_en": "Cabinet approves 100 crore semiconductor mission", "headline_hi": "कैबिनेट मंजूरी", "source_tier": "tier1", "importance_score": 95},
        {"event_id": "ag1", "category": "Agriculture", "headline_en": "Minor district seed fair held", "headline_hi": "बीज मेला", "source_tier": "tier2", "importance_score": 45},
    ])
    ranked_ids = [s.story_id for s in reg.get_stories()]
    assert ranked_ids[0] == "nat1"


def test_deep_green_gold_branding_and_watchdog_cooldown(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    import main as main_mod
    from config.branding import BRAND_PALETTE, BRANDING_CONFIG

    assert BRAND_PALETTE["primary"].upper() == "#0B4F35"
    assert BRAND_PALETTE["gold_accent"].upper() == "#D97706"
    assert "UNIVERSAL EXAM EDITION" in BRANDING_CONFIG["tagline"]

    (tmp_path / "state" / "locks").mkdir(parents=True)
    jobs_path = tmp_path / "state" / "jobs.json"
    jobs_path.write_text(json.dumps({
        "daily_2026-12-14": {
            "job_type": "daily",
            "status": "failed",
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "run_attempts": 1,
        }
    }), encoding="utf-8")
    monkeypatch.setattr(main_mod, "ROOT", tmp_path)
    monkeypatch.setattr(main_mod, "JOBS_STATE_PATH", jobs_path)
    monkeypatch.setenv("ALP_WATCHDOG_CHECK_MISSING", "0")
    monkeypatch.setenv("ALP_WATCHDOG_RETRY_COOLDOWN_MINUTES", "30")
    assert main_mod.watchdog() == 0
    plan = json.loads((tmp_path / "recovery_plan.json").read_text(encoding="utf-8"))
    assert plan["actions"] == []
    assert any("cooldown" in r["reason"] for r in plan["resolved"])


def test_monthly_catchup_day2_uses_previous_month_and_retention_is_45_days(tmp_path):
    from pipeline.windows import collect_window
    from scripts import fetch_daily_editions as fde

    s, e = collect_window("monthly", "2026-12-02")
    assert s.date().isoformat() == "2026-11-01"
    assert e.date().isoformat() == "2026-11-30"

    s_mid, e_mid = collect_window("monthly", "2026-12-14")
    assert s_mid.date().isoformat() == "2026-12-01"
    assert e_mid.date().isoformat() == "2026-12-14"

    for wf in (".github/workflows/daily.yml", ".github/workflows/weekly.yml", ".github/workflows/monthly.yml"):
        raw = (ROOT / wf).read_text(encoding="utf-8")
        assert "retention-days: 45" in raw

    class _NoNetGH:
        def run_artifact(self, _rid):
            return None
        def download(self, _art):
            return None

    rep = fde.fetch("monthly", "2026-12-02", _NoNetGH(), {"daily_2026-11-19": {"status": "success"}}, tmp_path)
    assert rep["period"] == ["2026-11-01", "2026-11-30"]
    assert rep["missing"]["2026-11-19"] == "no checkpoint_run_id recorded"


def test_fetch_daily_editions_expired_lookup_and_sha256_integrity(tmp_path):
    import hashlib
    import io
    import zipfile
    from scripts import fetch_daily_editions as fde

    def _make_zip(day: str) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(f"data/content/daily_{day}.json", json.dumps({"items": [{"title": day}]}))
            zf.writestr(f"data/mcq/daily_{day}.json", json.dumps({"mcqs": [{"q": day}]}))
        return buf.getvalue()

    z19 = _make_zip("2026-11-19")
    sha19 = hashlib.sha256(z19).hexdigest()
    z20 = _make_zip("2026-11-20")

    class _Resp:
        def __init__(self, status, payload=None, content=b""):
            self.status_code, self._payload, self.content = status, payload, content

        def json(self):
            return self._payload

    class _Sess:
        def __init__(self):
            self.headers = {}

        def get(self, url, params=None, timeout=None, allow_redirects=True):
            if url.endswith("/actions/workflows/daily.yml/runs"):
                return _Resp(200, {"workflow_runs": [
                    {"id": 99019, "display_title": "Daily Current Affairs 2026-11-19", "conclusion": "success", "created_at": "2026-11-19T01:00:00Z"},
                ]})
            if url.endswith("/actions/runs/99019/artifacts"):
                return _Resp(200, {"artifacts": [{
                    "id": 70019, "name": "pipeline-checkpoints", "expired": False,
                    "digest": f"sha256:{sha19}", "archive_download_url": "https://dl.example/99019?sig=secret",
                }]})
            if url.endswith("/actions/runs/99018/artifacts"):
                return _Resp(200, {"artifacts": [{
                    "id": 70018, "name": "pipeline-checkpoints", "expired": True,
                    "archive_download_url": "https://dl.example/99018?sig=secret",
                }]})
            if url.endswith("/actions/runs/99020/artifacts"):
                return _Resp(200, {"artifacts": [{
                    "id": 70020, "name": "pipeline-checkpoints", "expired": False,
                    "digest": "sha256:" + ("0" * 64), "archive_download_url": "https://dl.example/99020?sig=secret",
                }]})
            if url.endswith("/actions/runs/99021/artifacts"):
                return _Resp(200, {"artifacts": []})
            if "dl.example/99019" in url:
                return _Resp(200, content=z19)
            if "dl.example/99020" in url:
                return _Resp(200, content=z20)
            return _Resp(404, {})

    gh = fde.GitHub("o/r", "tok", session=_Sess())
    jobs = {
        "daily_2026-11-18": {"status": "success", "checkpoint_run_id": "99018"},
        "daily_2026-11-19": {"status": "success", "checkpoint_run_id": None},
        "daily_2026-11-20": {"status": "success", "checkpoint_run_id": "99020"},
        "daily_2026-11-21": {"status": "success", "checkpoint_run_id": "99021"},
    }
    rep = fde.fetch("monthly", "2026-12-02", gh, jobs, tmp_path)
    assert rep["coverage_period"] == "2026-11-01..2026-11-30"
    assert rep["found"] == ["2026-11-19"]
    assert rep["downloads"]["2026-11-19"] == {
        "source": "daily_run", "run_id": "99019", "artifact_id": 70019, "sha256": sha19
    }
    assert "sig=secret" not in json.dumps(rep)
    assert rep["missing"]["2026-11-18"] == "artifact expired"
    assert rep["missing"]["2026-11-20"] == "artifact sha256 mismatch"
    assert rep["missing"]["2026-11-21"] == "artifact missing/deleted"
    assert "2026-11-18" in rep["missing_dates"]





