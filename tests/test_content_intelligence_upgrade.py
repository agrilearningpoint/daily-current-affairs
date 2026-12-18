# -*- coding: utf-8 -*-
"""Comprehensive regression tests for the Content Intelligence Engine upgrade.

Covers:
1. Source scraping artifact scrubbing & fail-closed QA/completeness rejection.
2. Adaptive educational content synthesis (What Happened, Background, Concept,
   Important Details, Why Important, Exam Perspective, Key Takeaways) + claim
   traceability + event_date vs published_at separation.
3. Canonical agriculture & competitive-exam Hindi glossary and bilingual parity.
4. MCQ engine anti-truncation (statement_based / correctly_matched), dateline-state
   blocking, state alias leakage prevention, and examiner stem validation.
5. Educational completeness scoring (>=85/100 strict gate) and real dry-run PDF
   acceptance verification preserving accepted PDF visual design.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

from pipeline.completeness import (
    score_item_educational_quality,
    validate_content_completeness,
)
from pipeline.content_sanitizer import (
    audit_item_fields,
    clean_explanation_text,
    has_scraping_artifacts,
    strip_scraping_artifacts,
)
from pipeline.educational_writer import (
    detect_educational_category,
    enrich_edition_educational,
    enrich_item_educational,
    extract_claim_traceability,
    match_concept_explainer,
)
from pipeline.hindi_editor import edit_hindi_text
from pipeline.hindi_postfix import apply_glossary
from pipeline.mcq_builder import STATE_ALIASES, state_mcq
from pipeline.mcq_distribution import (
    build_correctly_matched_from_mcq,
    build_statement_based_from_mcq,
)
from pipeline.mcq_examiner import examine_mcq


def _load_qa_module():
    root = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location("pdf_qa_mod", root / "agents" / "19_pdf_qa.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules["pdf_qa_mod"] = mod
    spec.loader.exec_module(mod)
    return mod


# --------------------------------------------------------------------------- #
# 1. Scraping Artifact Scrubbing & Fail-Closed Gates
# --------------------------------------------------------------------------- #
def test_scraping_artifacts_scrubbed_cleanly():
    raw1 = "New Delhi [India], December 16 (ANI): Cabinet approved MSP for Rabi crops. Tweets by DDNewslive"
    clean1 = strip_scraping_artifacts(raw1)
    assert "ANI" not in clean1
    assert "Tweets by" not in clean1
    assert "Cabinet approved MSP for Rabi crops." in clean1
    assert has_scraping_artifacts(raw1)
    assert not has_scraping_artifacts(clean1)

    raw2 = "HomeIndia [ Wednesday, December 16, 2026. Photo:. India and EU advance FTA talks."
    clean2 = clean_explanation_text(raw2)
    assert "HomeIndia" not in clean2
    assert "Photo:." not in clean2
    assert "Wednesday" not in clean2
    assert "India and EU advance FTA talks." in clean2


def test_completeness_and_item_audit_reject_scraping_artifacts_fail_closed():
    bad_item = {
        "event_id": "art_001",
        "headline_en": "Cabinet approves MSP for Rabi crops 2026-27",
        "headline_hi": "मंत्रिमंडल ने रबी फसलों 2026-27 के लिए एमएसपी को मंजूरी दी",
        "key_points_en": ["New Delhi [India], December 16 (ANI): MSP for Safflower hiked. Tweets by DDNewslive"],
        "key_points_hi": ["कुसुम का न्यूनतम समर्थन मूल्य बढ़ाया गया।"],
        "detailed_explanation_en": "MSP for Rabi crops increased for marketing season 2026-27.",
        "detailed_explanation_hi": "रबी विपणन सत्र 2026-27 के लिए एमएसपी बढ़ाया गया।",
        "source": {"name": "PIB", "url": "https://pib.gov.in/test"},
    }
    issues = audit_item_fields(bad_item)
    assert any(i["severity"] == "error" and i["code"].startswith("scraping_artifact:") for i in issues)

    rep = validate_content_completeness({"items": [bad_item]})
    assert not rep.passed
    assert rep.scraping_artifact_count >= 1


def test_pdf_qa_rejects_scraping_artifact_leakage():
    qa = _load_qa_module()
    rep = qa.QAReport(pdf_path="dummy.pdf")
    qa.check_editorial_quality(rep, "Daily Current Affairs. Tweets by DDNewslive. HomeIndia.")
    assert any(i.severity == "error" and i.code == "scraping_artifact_leakage" for i in rep.issues)


# --------------------------------------------------------------------------- #
# 2. Educational Content Intelligence Engine & Claim Traceability
# --------------------------------------------------------------------------- #
def test_educational_writer_enriches_agri_story_above_85_score():
    item: Dict[str, Any] = {
        "event_id": "msp_2026",
        "headline_en": "CCEA approves higher Minimum Support Price for Rabi crops for 2026-27",
        "headline_hi": "आर्थिक मामलों की मंत्रिमंडलीय समिति ने 2026-27 के लिए रबी फसलों के उच्च एमएसपी को मंजूरी दी",
        "key_points_en": [
            "The Cabinet Committee on Economic Affairs approved MSP increases for all mandated Rabi crops for Marketing Season 2026-27.",
            "Safflower received the highest absolute increase of Rs 600 per quintal, while Lentil (Masur) increased by Rs 300 per quintal.",
        ],
        "key_points_hi": [
            "आर्थिक मामलों की मंत्रिमंडलीय समिति ने विपणन सत्र 2026-27 के लिए खरीफ फसलों के लिए सभी मंडेटेड रबी फसलों के एमएसपी में वृद्धि को मंजूरी दी।",
            "कापस (सफेदर) में ₹600 प्रति क्विंटल की सर्वाधिक वृद्धि हुई, जबकि लेंटिल में ₹300 प्रति क्विंटल की वृद्धि हुई।",
        ],
        "detailed_explanation_en": "CCEA approved MSP hikes for Rabi Marketing Season 2026-27 based on CACP recommendations.",
        "detailed_explanation_hi": "सीएसीपी की सिफारिशों के आधार पर रबी विपणन सत्र 2026-27 के लिए एमएसपी वृद्धि को मंजूरी दी गई।",
        "exam_fact_en": "CCEA approves higher Minimum Support Price for Rabi crops for 2026-27",
        "exam_fact_hi": "आर्थिक मामलों की मंत्रिमंडलीय समिति ने 2026-27 के लिए रबी फसलों के उच्च एमएसपी को मंजूरी दी",
        "raw_facts": "CCEA approved MSP for Rabi Marketing Season 2026-27. Safflower rose by Rs 600 per quintal and Lentil by Rs 300 per quintal.",
        "published_at": "2026-12-16T08:00:00Z",
        "source": {"name": "PIB", "url": "https://pib.gov.in/msp2026"},
        "static_facts": {
            "entity_en": "Commission for Agricultural Costs and Prices (CACP)",
            "pairs": [
                {
                    "en": "CACP was established in 1965 (originally as Agricultural Prices Commission) under the Ministry of Agriculture and Farmers Welfare.",
                    "hi": "सीएसीपी की स्थापना 1965 में कृषि एवं किसान कल्याण मंत्रालय के अंतर्गत की गई थी।",
                }
            ],
        },
    }

    assert detect_educational_category(item) == "agriculture"
    assert match_concept_explainer(item["headline_en"])["concept_key"] == "MSP"

    enriched = enrich_item_educational(item)
    edu = enriched["educational_sections"]
    assert edu["category"] == "agriculture"
    assert "A2+FL" in edu["understand_concept_en"]
    assert "CACP" in edu["understand_concept_en"]
    assert "UPSSSC AGTA" in edu["exam_perspective_en"]
    assert "Concept:" in enriched["detailed_explanation_en"]
    assert "अवधारणा:" in enriched["detailed_explanation_hi"]

    # Headline echo in exam_fact replaced with substantive fact
    assert enriched["exam_fact_en"] != enriched["headline_en"]

    # Hindi glossary repairs applied automatically
    joined_hi = " ".join(enriched["key_points_hi"])
    assert "कुसुम" in joined_hi
    assert "मसूर" in joined_hi
    assert "खरीफ फसलों के लिए सभी मंडेटेड रबी" not in joined_hi

    # Claim traceability & event_date vs published_at separation
    trace = extract_claim_traceability(enriched)
    assert trace["source_name"] == "PIB"
    assert trace["published_at"] == "2026-12-16T08:00:00Z"
    assert trace["event_date"] == "2026-27"
    assert trace["grounded_claims"] >= 2

    # Educational completeness score passes >=85 strict gate
    score = score_item_educational_quality(enriched)
    assert score["total"] >= 85, f"Expected >=85, got {score}"
    rep = validate_content_completeness({"items": [enriched]}, strict_educational=True, min_educational_score=85.0)
    assert rep.passed
    assert rep.educational_score >= 85.0


# --------------------------------------------------------------------------- #
# 3. Canonical Hindi Agriculture & Competitive-Exam Glossary
# --------------------------------------------------------------------------- #
def test_canonical_hindi_agri_and_exam_glossary():
    assert "कुसुम" in apply_glossary("MSP for Safflower hiked", "कापस (सफेदर) का एमएसपी बढ़ा")
    assert "अधिदेशित रबी फसलों" in apply_glossary("All mandated Rabi crops", "खरीफ फसलों के लिए सभी मंडेटेड रबी")
    assert "डीआरडीओ" in apply_glossary("DRDO tested missile", "डॉ.डी.आर.डी.ओ. ने मिसाइल का परीक्षण किया")
    assert "एपीडा" in apply_glossary("APEDA exports", "एपीईडीए ने निर्यात बढ़ाया")
    assert "भारतीय प्रतिस्पर्धा आयोग" in apply_glossary("CCI approved merger", "भारत प्रतियोगिता आयोग ने मंजूरी दी")
    assert "बैल श्रम" in apply_glossary("Cost includes bullock labour", "लागत में बुलॉक लेबर शामिल है")
    assert "झंडी दिखाकर रवाना" in apply_glossary("PM flagged off express train", "प्रधानमंत्री ने ट्रेन का ध्वजारोहण किया")
    assert "ध्वजारोहण" in apply_glossary("PM hoisted national flag", "प्रधानमंत्री ने ध्वजारोहण किया")
    assert "हमीरपुर" in edit_hindi_text("हमिरपुर जिले में कृषि मेला आयोजित हुआ।")
    assert "वर्षांत" in edit_hindi_text("मंत्रालय ने वर्ष आहांत समीक्षा जारी की।")


# --------------------------------------------------------------------------- #
# 4. MCQ Engine: Anti-Truncation, Anti-Dateline, Examiner Validation
# --------------------------------------------------------------------------- #
def test_statement_based_and_matched_mcqs_never_truncate_mid_word():
    base_mcq = {
        "question_en": "Which institution developed the processed steel-slag road construction technology?",
        "question_hi": "प्रसंस्कृत स्टील-स्लैग सड़क निर्माण तकनीक किस संस्थान ने विकसित की है?",
        "options": [
            "CSIR-CRRI / सीएसआईआर-सीआरआरआई",
            "ISRO / इसरो",
            "DRDO / डीआरडीओ",
            "ICAR / आईसीएआर",
            "BARC / बार्क",
        ],
        "correct": "A",
        "explanation_en": "CSIR-CRRI developed steel-slag road technology.",
        "explanation_hi": "सीएसआईआर-सीआरआरआई ने स्टील-स्लैग सड़क तकनीक विकसित की।",
        "event_id": "crri_1",
    }
    ci = {
        "event_id": "crri_1",
        "headline_en": "India expands sustainable steel-slag-based road construction technology across border highways and rural connectivity corridors of the country",
        "headline_hi": "भारत सीमावर्ती राजमार्गों और ग्रामीण संपर्क गलियारों में टिकाऊ स्टील-स्लैग आधारित सड़क निर्माण तकनीक का विस्तार कर रहा है",
        "key_points_en": [
            "Processed steel-slag aggregates replace natural stone aggregates in heavy-duty highway construction and long-term road-maintenance operations across border regions."
        ],
        "key_points_hi": [
            "प्रसंस्कृत स्टील-स्लैग एग्रीगेट्स सीमावर्ती क्षेत्रों में भारी राजमार्ग निर्माण और दीर्घकालिक सड़क रखरखाव कार्यों में प्राकृतिक पत्थरों का स्थान लेते हैं।"
        ],
    }
    seen = set()
    stmt = build_statement_based_from_mcq(base_mcq, ci, seen, lambda c, _ci, _s: True)
    assert stmt is not None
    assert "(I)" in stmt["question_en"] and "(II)" in stmt["question_en"]
    assert stmt["question_en"].endswith("?")
    assert not stmt["question_en"].endswith("-")

    matched = build_correctly_matched_from_mcq(base_mcq, ci, seen, lambda c, _ci, _s: True)
    assert matched is not None
    assert matched["question_en"].endswith("?")
    assert "' " not in matched["question_en"]
    # Must not end quoted phrase with dangling preposition "of"
    assert "of'" not in matched["question_en"]


def test_state_mcq_blocks_dateline_delhi_and_incidental_attendees():
    assert STATE_ALIASES.get("UP") == "Uttar Pradesh"
    assert STATE_ALIASES.get("MP") == "Madhya Pradesh"

    ci_fta = {
        "event_id": "fta_01",
        "headline_en": "India-EU Free Trade Agreement negotiations enter decisive phase",
        "headline_hi": "भारत-यूरोपीय संघ मुक्त व्यापार समझौता वार्ता निर्णायक चरण में पहुंची",
        "key_points_en": ["New Delhi [India], December 16 (ANI): Negotiators reviewed agricultural tariffs."],
        "key_points_hi": ["वार्ताकारों ने कृषि शुल्कों की समीक्षा की।"],
    }
    assert state_mcq(ci_fta, "New Delhi [India], December 16 (ANI): India-EU FTA talks progressed.") is None

    ci_niti = {
        "event_id": "niti_01",
        "headline_en": "NITI Aayog releases national framework for rural infrastructure",
        "headline_hi": "नीति आयोग ने ग्रामीण अवसंरचना के लिए राष्ट्रीय ढांचा जारी किया",
        "key_points_en": ["The report was launched in presence of Chief Secretary, Government of Manipur."],
        "key_points_hi": ["रिपोर्ट का विमोचन मणिपुर के मुख्य सचिव की उपस्थिति में किया गया।"],
    }
    assert state_mcq(ci_niti, "NITI Aayog launched the report in presence of Chief Secretary, Government of Manipur.") is None


def test_examiner_rejects_truncated_statement_and_dangling_phrase():
    bad_stmt = {
        "question_en": "Consider the following statements: (I) CSIR-CRRI developed road-maint",
        "question_hi": "निम्नलिखित कथनों पर विचार करें: (I) सीएसआईआर-सीआरआरआई ने सड़क",
        "options": ["A / अ", "B / ब", "C / स", "D / द", "E / इ"],
        "correct": "A",
        "explanation_en": "CSIR-CRRI developed steel-slag road technology.",
        "explanation_hi": "सीएसआईआर-सीआरआरआई ने तकनीक विकसित की।",
    }
    r1 = examine_mcq(bad_stmt)
    assert not r1["passed"]
    assert any("truncated" in c.lower() for c in r1["critical_errors"])

    bad_match = {
        "question_en": "With reference to the development 'High Court suspends village panchayat of', which option is correct?",
        "question_hi": "घटनाक्रम के संदर्भ में कौन सा विकल्प सही है?",
        "options": ["A / अ", "B / ब", "C / स", "D / द", "E / इ"],
        "correct": "A",
        "explanation_en": "Explanation text.",
        "explanation_hi": "व्याख्या पाठ।",
    }
    r2 = examine_mcq(bad_match)
    assert not r2["passed"]
    assert any("dangling" in c.lower() for c in r2["critical_errors"])


# --------------------------------------------------------------------------- #
# 5. End-to-End Enriched Dry-Run PDF Acceptance Test
# --------------------------------------------------------------------------- #
def test_enriched_edition_builds_clean_pdf_and_passes_qa(tmp_path):
    from src.generate_pdf import generate_pdf

    base_items: List[Dict[str, Any]] = []
    mcqs: List[Dict[str, Any]] = []
    topics = [
        (
            "e1",
            "CCEA approves Minimum Support Price increase for Rabi crops 2026-27",
            "आर्थिक मामलों की मंत्रिमंडलीय समिति ने 2026-27 के लिए रबी फसलों के एमएसपी में वृद्धि को मंजूरी दी",
            "Safflower received an increase of Rs 600 per quintal and Lentil rose by Rs 300 per quintal for Rabi Marketing Season 2026-27.",
            "रबी विपणन सत्र 2026-27 के लिए कुसुम के एमएसपी में ₹600 प्रति क्विंटल और मसूर में ₹300 प्रति क्विंटल की वृद्धि की गई।",
            "Which body recommends Minimum Support Price (MSP) for mandated crops in India?",
            "भारत में अधिदेशित फसलों के लिए न्यूनतम समर्थन मूल्य (MSP) की सिफारिश कौन सा निकाय करता है?",
            ["CACP / कृषि लागत एवं मूल्य आयोग", "FCI / भारतीय खाद्य निगम", "NABARD / नाबार्ड", "SEBI / सेबी", "RBI / आरबीआई"],
            "A",
        ),
        (
            "e2",
            "CSIR-CRRI expands steel-slag road technology across border highways",
            "CSIR-CRRI ने सीमावर्ती राजमार्गों में स्टील-स्लैग सड़क तकनीक का विस्तार किया",
            "CSIR-Central Road Research Institute processed steel-slag aggregates replace natural stone in durable highway construction.",
            "सीएसआईआर-केंद्रीय सड़क अनुसंधान संस्थान की प्रसंस्कृत स्टील-स्लैग तकनीक टिकाऊ राजमार्ग निर्माण में प्राकृतिक पत्थरों का विकल्प प्रदान करती है।",
            "Which research institute developed the processed steel-slag road construction technology in India?",
            "भारत में प्रसंस्कृत स्टील-स्लैग सड़क निर्माण तकनीक किस अनुसंधान संस्थान ने विकसित की है?",
            ["CSIR-CRRI / सीएसआईआर-सीआरआरआई", "ISRO / इसरो", "ICAR / आईसीएआर", "DRDO / डीआरडीओ", "BARC / बार्क"],
            "A",
        ),
        (
            "e3",
            "India and European Union advance Free Trade Agreement negotiations on agro-exports",
            "भारत और यूरोपीय संघ ने कृषि-निर्यात पर मुक्त व्यापार समझौता वार्ता को आगे बढ़ाया",
            "Negotiators discussed tariff-rate quotas and market access for Indian agricultural and processed food exporters.",
            "वार्ताकारों ने भारतीय कृषि और प्रसंस्कृत खाद्य निर्यातकों के लिए टैरिफ-रेट कोटा और बाजार पहुंच पर चर्चा की।",
            "Which Indian authority promotes exports of scheduled agricultural and processed food products?",
            "कौन सा भारतीय प्राधिकरण अनुसूचित कृषि और प्रसंस्कृत खाद्य उत्पादों के निर्यात को बढ़ावा देता है?",
            ["APEDA / एपीडा", "FCI / भारतीय खाद्य निगम", "CCI / भारतीय प्रतिस्पर्धा आयोग", "NPCI / एनपीसीआई", "SEBI / सेबी"],
            "A",
        ),
    ]

    for eid, hl_en, hl_hi, body_en, body_hi, q_en, q_hi, opts, ans in topics:
        base_items.append({
            "event_id": eid,
            "headline_en": hl_en,
            "headline_hi": hl_hi,
            "key_points_en": [body_en],
            "key_points_hi": [body_hi],
            "detailed_explanation_en": body_en,
            "detailed_explanation_hi": body_hi,
            "raw_facts": body_en,
            "source": {"name": "PIB", "url": f"https://pib.gov.in/{eid}"},
        })
        mcqs.append({
            "event_id": eid,
            "question_en": q_en,
            "question_hi": q_hi,
            "options": opts,
            "correct": ans,
            "explanation_en": body_en,
            "explanation_hi": body_hi,
        })

    content = {"date": "2026-12-17", "items": base_items}
    enrich_edition_educational(content)

    comp = validate_content_completeness(content, strict_educational=True, min_educational_score=85.0)
    assert comp.passed, f"Completeness failed: {comp.to_dict()}"
    assert comp.educational_score >= 85.0

    out_pdf = tmp_path / "enriched_daily_test.pdf"
    generated = generate_pdf(content, mcqs, output_path=str(out_pdf), date_str="2026-12-17")
    assert Path(generated).exists()
    assert Path(generated).stat().st_size > 20_000

    # Verify extracted PDF text contains educational concepts and zero scraping artifacts
    qa = _load_qa_module()
    doc = qa.open_pdf_document(generated)
    full_text = "\n".join(p.get_text("text") for p in doc)
    doc.close()
    assert "Minimum Support Price" in full_text
    assert "Tweets by" not in full_text
    assert "HomeIndia" not in full_text


def test_midtext_and_bullet_wire_datelines_scrubbed_cleanly():
    raw = "Policy update: • New Delhi [India], December 17 (ANI): Cabinet approved agri exports. Lucknow [India], Dec 17 (PTI): State launched scheme."
    cleaned = clean_explanation_text(raw)
    assert "(ANI)" not in cleaned
    assert "(PTI)" not in cleaned
    assert "[India]" not in cleaned
    assert "Cabinet approved agri exports." in cleaned
    assert not has_scraping_artifacts(cleaned)


def test_photo_credit_never_becomes_bare_photo_dot():
    assert clean_explanation_text("Photo: PIB") == "Photo: PIB"
    assert clean_explanation_text("Photo: ANI") == "Photo: ANI"
    assert clean_explanation_text("Photo:.") == ""
    assert clean_explanation_text("Cabinet approved scheme. Photo:.") == "Cabinet approved scheme."


def test_clip_words_never_leaves_dangling_hindi_postposition():
    from pipeline.text_normalize import clip_words
    sample = "भारत सरकार ने किसानों की आय बढ़ाने के लिए नई कृषि योजना शुरू की है"
    clipped = clip_words(sample, 42)
    assert not clipped.endswith("के लिए…")
    assert not clipped.endswith("में…")
    assert not clipped.endswith("और…")


def test_strip_dangling_ellipsis_tails_and_mcq_clip():
    from pipeline.text_normalize import clip_words, strip_dangling_ellipsis_tails
    from pipeline.mcq_builder import _clip
    from src.generate_pdf import _clean_text_for_display

    # Exact regression from 2026-12-18 live run 50248488081
    quoted_hi = (
        '"MoD ने भारतीय नौसेना के लिए Barak Point Defence Missile System '
        'के आधुनिकीकरण और obsolescence प्रबंधन के लिए…" — यह घटनाक्रम किस देश से संबंधित है?'
    )
    cleaned = strip_dangling_ellipsis_tails(quoted_hi)
    assert "के लिए…" not in cleaned
    assert "प्रबंधन…" in cleaned
    assert "भारतीय नौसेना के लिए Barak" in cleaned  # non-ellipsis 'के लिए' preserved

    # Display cleaner protects render time even if upstream emitted quoted dangling ellipsis
    disp = _clean_text_for_display(quoted_hi)
    assert "के लिए…" not in disp

    # English dangling preposition before ellipsis inside quotes
    quoted_en = 'Which country is associated with "MoD inks contract for upgradation & obsolescence management of…"?'
    cleaned_en = strip_dangling_ellipsis_tails(quoted_en)
    assert " of…" not in cleaned_en
    assert "management…" in cleaned_en

    # mcq_builder._clip delegates to clip_words and never stops on 'के लिए…' or 'of…'
    long_hi = "MoD ने भारतीय नौसेना के लिए Barak Point Defence Missile System के आधुनिकीकरण और obsolescence प्रबंधन के लिए बड़ा अनुबंध किया"
    clipped_hi = _clip(long_hi, 112)
    assert not clipped_hi.endswith("के लिए…")
    assert not clipped_hi.endswith("के…")
    assert clip_words(long_hi, 112) == clipped_hi


def test_hindi_editor_allows_scientific_strain_codes_but_blocks_english_prose():
    from pipeline.hindi_editor import audit_edition_hindi, review_hindi_line

    # Exact regression from 2026-12-18 run 50256029780
    for code in [
        "H7N9 (Clade 3.0.0.1)",
        "H5N1 (Clade 2.3.2.1a)",
        "H3N8 (Clade 1.0.0.1)",
        "H9N2 (Clade 2.0.0.2)",
        "H5N8 (Clade 1.1.1.1)",
        "PSLV-C58",
        "ISO 9001:2015",
    ]:
        rev = review_hindi_line(code, code)
        assert rev["ok"] is True
        assert rev["critical"] is False
        assert "missing_devanagari" not in rev["issues"]

    # English prose sentences must still fail missing_devanagari
    bad = review_hindi_line("Cabinet approves MSP hike", "Only English text here")
    assert bad["critical"] is True
    assert "missing_devanagari" in bad["issues"]

    bad_num = review_hindi_line("Scheme launched in 2026", "Both statements 1 and 2 are correct")
    assert bad_num["critical"] is True
    assert "missing_devanagari" in bad_num["issues"]

    # Full edition audit passes with scientific strain MCQ options
    mcq = {
        "event_id": "ee43fc501f9458af",
        "question_en": "Which avian influenza strain was detected?",
        "question_hi": "कौन सा एवियन इन्फ्लूएंजा स्ट्रेन पाया गया?",
        "options": ["H7N9 (Clade 3.0.0.1)", "H5N1 (Clade 2.3.2.1a)", "H3N8 (Clade 1.0.0.1)", "H9N2 (Clade 2.0.0.2)", "H5N8 (Clade 1.1.1.1)"],
        "options_hi": ["H7N9 (Clade 3.0.0.1)", "H5N1 (Clade 2.3.2.1a)", "H3N8 (Clade 1.0.0.1)", "H9N2 (Clade 2.0.0.2)", "H5N8 (Clade 1.1.1.1)"],
        "explanation_en": "H5N1 (Clade 2.3.2.1a) was detected.",
        "explanation_hi": "H5N1 (Clade 2.3.2.1a) स्ट्रेन पाया गया।",
    }
    rep = audit_edition_hindi(None, [mcq])
    assert rep["passed"] is True
