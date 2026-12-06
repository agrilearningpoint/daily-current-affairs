# -*- coding: utf-8 -*-
"""Regression and adversarial tests for Dec 1-2 D1 (sanitizer) and D2 (PDF QA)."""
from __future__ import annotations

import importlib.util
import logging
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline import content_sanitizer as cs  # noqa: E402


def _load_qa19():
    name = "dec01_qa19_mod"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, str(ROOT / "agents" / "19_pdf_qa.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


# =============================================================================
# D1: Hindi sanitizer, numeric quantities, short stubs, consistency & LOW #2
# =============================================================================
class TestDec01D1Sanitizer:
    def test_repairs_dangling_hindi_ending_preserving_main_clause(self):
        broken = "प्रधानमंत्री ने नई कृषि योजना समर्पित की जिसकी लागत लगभग रुपये"
        repaired = cs.repair_dangling_sentence(broken)
        assert repaired == "प्रधानमंत्री ने नई कृषि योजना समर्पित की।"
        assert cs.clip_dangling(broken) == repaired
        assert cs.clean_line(broken) == repaired

    def test_repairs_short_dangling_hindi_stub_ending_in_verb_plus_orphan(self):
        stub = "योजना की घोषणा की और"
        assert cs.repair_dangling_sentence(stub) == "योजना की घोषणा की।"
        assert cs.clip_dangling(stub) == "योजना की घोषणा की।"
        assert cs.clean_line(stub) == "योजना की घोषणा की।"

        stub2 = "परियोजना प्रारंभ हुई में"
        assert cs.repair_dangling_sentence(stub2) == "परियोजना प्रारंभ हुई।"

    def test_does_not_damage_numeric_quantity_tails_default_mode(self):
        for sample in (
            "500 रुपये",
            "500 करोड़ रुपये",
            "केंद्र सरकार ने परियोजना के लिए 500 करोड़ रुपये",
            "किसानों को अनुदान 500 रुपये",
            "केंद्र सरकार ने किसानों को 500 करोड़ रुपये।",
        ):
            out = cs.repair_dangling_sentence(sample)
            assert "रुपये" in out, f"Damaged numeric quantity tail in {sample!r} -> {out!r}"
            assert not out.rstrip("।.").endswith(("500", "500 करोड़"))

    def test_trailing_postposition_after_numeric_tail_does_not_sever_rupaye(self):
        sample = "केंद्र ने किसानों के हित में बजट 500 करोड़ रुपये और"
        out = cs.repair_dangling_sentence(sample)
        assert "500 करोड़ रुपये" in out
        assert not out.rstrip("।.").endswith("500 करोड़")

    def test_drops_unrecoverable_numeric_dangling_fragments_when_requested(self):
        for sample in (
            "500 रुपये",
            "500 करोड़ रुपये",
            "केंद्र सरकार ने परियोजना के लिए 500 करोड़ रुपये",
            "किसानों को अनुदान 500 रुपये",
        ):
            assert cs.repair_dangling_sentence(sample, drop_if_unrepairable=True) == ""
            assert cs.clip_dangling(sample, drop_if_unrepairable=True) == ""

    def test_drop_if_unrepairable_false_never_leaks_unrecoverable_fragments(self):
        for unrecoverable in (
            "लागत लगभग रुपये",
            "लगभग रुपये।",
            "के लिए।",
            "में।",
            "worth around Rs.",
            "केंद्र की योजना के लिए",
            "योजना की लागत लगभग रुपये",
            "किसानों को वितरित किए जाने वाले रुपये",
        ):
            assert cs.repair_dangling_sentence(unrecoverable, drop_if_unrepairable=False) == ""
            assert cs.clip_dangling(unrecoverable, drop_if_unrepairable=False) == ""
            assert cs.clean_line(unrecoverable) == ""

    def test_default_vs_drop_if_unrepairable_with_fallback_title(self):
        fallback_out = cs.repair_dangling_sentence(
            "योजना की लागत लगभग रुपये",
            fallback_title="केंद्र सरकार ने नई सिंचाई योजना को मंजूरी दी",
        )
        assert fallback_out == "केंद्र सरकार ने नई सिंचाई योजना को मंजूरी दी।"

    def test_preserves_valid_short_complete_hindi_sentences_and_prefixes(self):
        short_prefix = "केंद्र ने योजना शुरू की। किसानों के लिए 500 रुपये"
        assert cs.repair_dangling_sentence(short_prefix) == "केंद्र ने योजना शुरू की।"
        assert cs.clip_dangling(short_prefix) == "केंद्र ने योजना शुरू की।"
        assert cs.clean_line(short_prefix) == "केंद्र ने योजना शुरू की।"

        s1 = "सरकार ने 500 करोड़ रुपये की योजना शुरू की। परियोजना की लागत लगभग रुपये"
        assert cs.repair_dangling_sentence(s1) == "सरकार ने 500 करोड़ रुपये की योजना शुरू की।"
        assert cs.repair_dangling_sentence(s1, drop_if_unrepairable=True) == "सरकार ने 500 करोड़ रुपये की योजना शुरू की।"
        assert cs.clip_dangling(s1) == "सरकार ने 500 करोड़ रुपये की योजना शुरू की।"

        s2 = "सरकार ने किसानों को दिए 500 करोड़ रुपये। अगली परियोजना की लागत लगभग रुपये"
        assert cs.repair_dangling_sentence(s2, drop_if_unrepairable=True) == "सरकार ने किसानों को दिए 500 करोड़ रुपये।"
        assert cs.clip_dangling(s2, drop_if_unrepairable=True) == "सरकार ने किसानों को दिए 500 करोड़ रुपये।"

    def test_sanitizer_and_stage19_consistency_for_valid_numeric_rupee_sentences(self):
        qa = _load_qa19()
        valid_num_sentence = "केंद्र सरकार ने किसानों को 500 करोड़ रुपये।"
        sanitized = cs.clean_line(valid_num_sentence)
        assert sanitized == valid_num_sentence

        rep = qa.QAReport("valid_num.pdf")
        qa.check_editorial_quality(rep, f"• {sanitized}\n• अगली कृषि खबर यहाँ शुरू होती है।\n")
        assert not any(i.code == "truncated_dangling_sentence" for i in rep.issues)

        # Bare रुपये without numeric amount MUST remain blocked
        rep_bad = qa.QAReport("bad_bare.pdf")
        qa.check_editorial_quality(rep_bad, "• किसानों को वितरित किए जाने वाले रुपये\n• अगली खबर।\n")
        assert any(i.code == "truncated_dangling_sentence" and i.severity == "error" for i in rep_bad.issues)

        # sanitize_lines drops unrecoverable stubs while keeping complete numeric sentences
        kept = cs.sanitize_lines(
            ["किसानों को वितरित किए जाने वाले रुपये", valid_num_sentence],
            title="केंद्र सरकार की नई कृषि सहायता योजना",
        )
        assert kept == [valid_num_sentence]


# =============================================================================
# D2: Wrapped Hindi danda, wrapped "के\nलिए", ellipsis & untouched thresholds
# =============================================================================
class TestDec01D2PdfQaRegex:
    def test_qa_thresholds_remain_unchanged(self, monkeypatch):
        for var in ("PDF_QA_MIN_PAGES", "PDF_QA_MAX_PAGES", "PDF_QA_SUBSTANTIVE_CHARS", "PDF_QA_NEAR_EMPTY_CHARS"):
            monkeypatch.delenv(var, raising=False)
        spec = importlib.util.spec_from_file_location("dec01_qa19_fresh", str(ROOT / "agents" / "19_pdf_qa.py"))
        qa = importlib.util.module_from_spec(spec)
        sys.modules["dec01_qa19_fresh"] = qa
        spec.loader.exec_module(qa)  # type: ignore[union-attr]
        assert qa.MIN_PAGES == 15
        assert qa.MAX_PAGES == 45
        assert qa.SUBSTANTIVE_CHARS == 600
        assert qa.NEAR_EMPTY_CHARS == 260

    def test_false_positive_protections_wrapped_danda_suffixes_and_valid_teasers(self):
        qa = _load_qa19()
        rep = qa.QAReport("wrapped.pdf")
        valid_wrapped = (
            "• केंद्र सरकार ने 2026 में\n"
            "।\n"
            "• यह एक महत्वपूर्ण कृषि योजना है जिसमें।\n"
            "• किसानों की आय बढ़ाने के लिए\n"
            "विशेष बजट आवंटित किया गया है।\n"
            "• केंद्र ने इस परियोजना को\n"
            "नए चरण में लागू किया और उसको।\n"
            "• प्रधानमंत्री ने राष्ट्रीय कृषि विकास योजना शुरू की…\n"
            "• Prime Minister Launches Soil Health Mission…\n"
        )
        qa.check_editorial_quality(rep, valid_wrapped)
        assert not any(i.code == "truncated_dangling_sentence" for i in rep.issues)

    @pytest.mark.parametrize(
        "bad_text",
        [
            "• सरकार ने किसानों की आय दोगुनी करने के लिए।",
            "• सरकार ने किसानों की आय दोगुनी करने के\tलिए ।",
            "सरकार ने किसानों के\nलिए।\nअगली खबर।",
            "• सरकार ने किसानों के\nलिए\n\n• अगली खबर।",
            "• किसानों की आय दोगुनी करने के लिए…",
            "• कृषि बजट 2026 में…",
            "• नई कृषि नीति को…",
            "• खाद्य सुरक्षा योजना और…",
            "• किसानों को सहायता देने हेतु 500 करोड़ रुपये…",
            "• परियोजना का क्रियान्वयन 2026 में।",
            "• नई कृषि नीति को।",
            "• खाद्य सुरक्षा योजना और।",
            "• Projects worth\taround\tRs. were launched.",
            "• परियोजना की लागत लगभग रुपये।",
        ],
    )
    def test_adversarial_false_negatives_and_inline_defects_still_block(self, bad_text):
        qa = _load_qa19()
        rep = qa.QAReport("bad.pdf")
        qa.check_editorial_quality(rep, bad_text)
        assert any(i.code == "truncated_dangling_sentence" and i.severity == "error" for i in rep.issues), bad_text

    def test_missing_pdf_reader_emits_warnings(self, tmp_path, monkeypatch, caplog):
        qa = _load_qa19()
        caplog.set_level(logging.WARNING, logger="agent.19_pdf_qa")
        pdf_path = tmp_path / "dummy.pdf"
        pdf_path.write_bytes(b"%PDF-1.4\n")

        class _FakePage:
            def get_text(self, kind="text"):
                return "Some text " * 60

            def get_fonts(self, full=True):
                return [(0, 0, 0, "Mukta")]

            def get_images(self, full=True):
                return []

        class _FakeReader:
            def __init__(self, path):
                self.pages = [_FakePage()]

        monkeypatch.setattr(qa, "fitz", None)
        monkeypatch.setattr(qa, "pypdf", type("FakePyPdf", (), {"PdfReader": _FakeReader})())
        monkeypatch.setattr(qa, "RENDER_CHECK", True)

        doc = qa.open_pdf_document(pdf_path)
        rep = qa.QAReport(str(pdf_path))
        qa.check_devanagari_shaping(rep, doc, "हिंदी पाठ")
        qa.run_qa(pdf_path)

        warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
        assert any("pypdf fallback reader" in m for m in warnings)
        assert any("get_texttrace" in m for m in warnings)
        assert any("Visual PDF QA skipped" in m for m in warnings)


# =============================================================================
# Blocker Fix: pipeline/content.py headline_hi fallback & Stage 12 / PDF path
# =============================================================================
class TestHeadlineHiBlockerFix:
    def test_unrepairable_single_sentence_dangling_headline_never_reverts(self, monkeypatch):
        from pipeline import content as pc

        monkeypatch.setattr(pc, "polish_with_ai", lambda text, raw_facts="": text)
        monkeypatch.setattr(pc, "extract_static_facts", lambda item: {})
        monkeypatch.setattr(pc, "_prefill_body_translation_cache", lambda *a, **kw: 0)

        dangling_headline = "किसानों की आय दोगुनी करने के लिए।"

        def fake_translate(text, task="general"):
            if task == "headline":
                return (dangling_headline, "ai_translator", 1.0)
            return ("किसानों को नई सिंचाई योजना का लाभ मिलेगा।", "ai_translator", 1.0)

        monkeypatch.setattr(pc, "translate_with_ai_or_fallback", fake_translate)

        stats = {
            "total_items": 1, "ai_passed": 0, "ai_failed": 0,
            "deterministic_fallback": 0, "untranslated": 0, "skipped_items": 0,
        }
        entry = pc._build_entry({
            "event_id": "ev_dangling_hl",
            "headline_en": "Centre expands irrigation scheme for farmers across India",
            "raw_facts": "The government expanded irrigation coverage across farming districts in India.",
            "source_name": "PIB",
            "source_url": "https://pib.gov.in/test",
            "source_tier": "tier1",
            "is_verified": True,
            "provenance_verified": True,
            "verification_mode": "live",
        }, stats)

        assert entry is not None
        assert entry["headline_hi"] == ""
        assert "के लिए" not in entry["headline_hi"]
        assert entry["needs_review"] is True

    def test_valid_short_hindi_headline_is_preserved(self, monkeypatch):
        from pipeline import content as pc

        monkeypatch.setattr(pc, "polish_with_ai", lambda text, raw_facts="": text)
        monkeypatch.setattr(pc, "extract_static_facts", lambda item: {})
        monkeypatch.setattr(pc, "_prefill_body_translation_cache", lambda *a, **kw: 0)

        valid_short_hl = "केंद्र ने नई कृषि योजना शुरू की"

        def fake_translate(text, task="general"):
            if task == "headline":
                return (valid_short_hl, "ai_translator", 1.0)
            return ("किसानों को समय पर सिंचाई सुविधा मिलेगी।", "ai_translator", 1.0)

        monkeypatch.setattr(pc, "translate_with_ai_or_fallback", fake_translate)

        stats = {
            "total_items": 1, "ai_passed": 0, "ai_failed": 0,
            "deterministic_fallback": 0, "untranslated": 0, "skipped_items": 0,
        }
        entry = pc._build_entry({
            "event_id": "ev_valid_hl",
            "headline_en": "Centre launches new agricultural scheme",
            "raw_facts": "Farmers will receive timely irrigation support across states under the scheme.",
            "source_name": "PIB",
            "source_url": "https://pib.gov.in/test2",
            "source_tier": "tier1",
            "is_verified": True,
            "provenance_verified": True,
            "verification_mode": "live",
        }, stats)

        assert entry is not None
        assert entry["headline_hi"] == pc.HEADLINE_PREFIX + valid_short_hl

    def test_stage12_reserve_exhaustion_cannot_leak_dangling_headline_to_pdf(self, tmp_path, monkeypatch):
        import json as _json
        import fitz
        import src.generate_pdf as gp
        from pipeline import content as pc

        spec = importlib.util.spec_from_file_location("dec01_s12_mod", str(ROOT / "agents" / "12_content_editor.py"))
        s12 = importlib.util.module_from_spec(spec)
        sys.modules["dec01_s12_mod"] = s12
        spec.loader.exec_module(s12)  # type: ignore[union-attr]

        monkeypatch.setattr(pc, "polish_with_ai", lambda text, raw_facts="": text)
        monkeypatch.setattr(pc, "extract_static_facts", lambda item: {})
        monkeypatch.setattr(pc, "_prefill_headline_translation_cache", lambda *a, **kw: 0)
        monkeypatch.setattr(pc, "_prefill_body_translation_cache", lambda *a, **kw: 0)

        dangling_headline = "किसानों की आय दोगुनी करने के लिए।"

        def fake_translate(text, task="general"):
            if task == "headline":
                return (dangling_headline, "ai_translator", 1.0)
            return ("सरकार ने किसानों को 500 करोड़ रुपये की सहायता प्रदान की।", "ai_translator", 1.0)

        monkeypatch.setattr(pc, "translate_with_ai_or_fallback", fake_translate)
        monkeypatch.setenv("DRY_RUN", "0")
        monkeypatch.setenv("MIN_VERIFIED_COUNT", "1")

        sel_path = tmp_path / "selected.json"
        out_path = tmp_path / "content.json"
        sel_path.write_text(
            _json.dumps({
                "items": [{
                    "event_id": "ev_exhausted_1",
                    "category": "Agriculture",
                    "headline_en": "Government announces major irrigation assistance for farmers",
                    "raw_facts": "Government provides Rs 500 crore irrigation assistance to farmers across states.",
                    "source_name": "PIB",
                    "source_url": "https://pib.gov.in/exhaust",
                    "source_tier": "tier1",
                    "is_verified": True,
                    "provenance_verified": True,
                    "verification_mode": "live",
                }],
                "reserves": [],
            }),
            encoding="utf-8",
        )

        class _Ctx:
            job_id = "daily_2026-12-02"
            job_type = "daily"
            job_date = "2026-12-02"

            def find_input(self, name):
                return sel_path if name == "selected" else None

            def output_path(self, name):
                return out_path

        monkeypatch.setattr("pipeline.agent_context.get_context", lambda: _Ctx())
        assert s12.main() == 0

        built = _json.loads(out_path.read_text(encoding="utf-8"))
        assert len(built["items"]) == 1
        assert built["items"][0]["headline_hi"] == ""

        # Render into PDF and verify Stage 19 sees zero dangling "के लिए।"
        mcq = [{
            "event_id": "ev_exhausted_1",
            "q_num": 1,
            "question_en": "Which sector receives the Rs 500 crore irrigation assistance?",
            "question_hi": "किस क्षेत्र को 500 करोड़ रुपये की सिंचाई सहायता मिली है?",
            "options": ["Agriculture", "Aviation", "Mining", "Telecom", "Tourism"],
            "options_hi": ["कृषि", "विमानन", "खनन", "दूरसंचार", "पर्यटन"],
            "correct": "A",
            "explanation_en": "Farmers receive Rs 500 crore irrigation assistance.",
            "explanation_hi": "सरकार ने किसानों को 500 करोड़ रुपये की सहायता प्रदान की।",
        }]
        pdf_out = tmp_path / "exhausted.pdf"
        gp.generate_pdf(built, mcq, output_path=str(pdf_out), date_str="2026-12-02")

        with fitz.open(str(pdf_out)) as doc:
            pdf_text = "\n".join(p.get_text() for p in doc)
        assert "के लिए।" not in pdf_text

        qa = _load_qa19()
        rep = qa.QAReport(str(pdf_out))
        qa.check_editorial_quality(rep, pdf_text)
        assert not any(i.code == "truncated_dangling_sentence" for i in rep.issues)


class TestSummaryHiFallbackLeakFix:
    @pytest.mark.parametrize(
        "dangling_hl",
        [
            "लागत लगभग 500 करोड़ रुपये",
            "सरकार ने 500 करोड़ रुपये",
            "किसानों की आय दोगुनी करने के लिए।",
        ],
    )
    def test_unrepairable_dangling_headline_cannot_enter_summary_hi_or_key_points_hi(
        self, monkeypatch, dangling_hl
    ):
        from pipeline import content as pc

        monkeypatch.setattr(pc, "polish_with_ai", lambda text, raw_facts="": text)
        monkeypatch.setattr(pc, "extract_static_facts", lambda item: {})
        monkeypatch.setattr(pc, "_prefill_body_translation_cache", lambda *a, **kw: 0)

        def fake_translate(text, task="general"):
            if task == "headline":
                return (dangling_hl, "ai_translator", 1.0)
            return ("किसानों के लिए।", "ai_translator", 1.0)

        monkeypatch.setattr(pc, "translate_with_ai_or_fallback", fake_translate)
        stats = {
            "total_items": 1, "ai_passed": 0, "ai_failed": 0,
            "deterministic_fallback": 0, "untranslated": 0, "skipped_items": 0,
        }
        entry = pc._build_entry({
            "event_id": "ev_no_leak_summary",
            "headline_en": "Government approves 500 crore rupee package for irrigation development",
            "raw_facts": "The central government approved a 500 crore rupee irrigation development package across districts.",
            "source_name": "PIB",
            "source_url": "https://pib.gov.in/test_sum",
            "source_tier": "tier1",
            "is_verified": True,
            "provenance_verified": True,
            "verification_mode": "live",
        }, stats)

        assert entry is not None
        assert entry["headline_hi"] == ""
        assert entry["key_points_hi"] == []
        assert entry["summary_hi"] == ""
        assert entry["needs_review"] is True

    def test_valid_short_headline_used_for_fallback_when_body_kps_dropped(self, monkeypatch):
        from pipeline import content as pc

        monkeypatch.setattr(pc, "polish_with_ai", lambda text, raw_facts="": text)
        monkeypatch.setattr(pc, "extract_static_facts", lambda item: {})
        monkeypatch.setattr(pc, "_prefill_body_translation_cache", lambda *a, **kw: 0)

        valid_short_hl = "केंद्र ने नई कृषि योजना शुरू की"

        def fake_translate(text, task="general"):
            if task == "headline":
                return (valid_short_hl, "ai_translator", 1.0)
            return ("किसानों के लिए।", "ai_translator", 1.0)

        monkeypatch.setattr(pc, "translate_with_ai_or_fallback", fake_translate)
        stats = {
            "total_items": 1, "ai_passed": 0, "ai_failed": 0,
            "deterministic_fallback": 0, "untranslated": 0, "skipped_items": 0,
        }
        entry = pc._build_entry({
            "event_id": "ev_valid_short_fb",
            "headline_en": "Centre launches new agricultural scheme for farmers",
            "raw_facts": "Farmers across districts will receive direct irrigation assistance under the new scheme.",
            "source_name": "PIB",
            "source_url": "https://pib.gov.in/test_short",
            "source_tier": "tier1",
            "is_verified": True,
            "provenance_verified": True,
            "verification_mode": "live",
        }, stats)

        assert entry is not None
        assert entry["headline_hi"] == pc.HEADLINE_PREFIX + valid_short_hl
        assert entry["key_points_hi"] == [valid_short_hl]
        assert entry["summary_hi"] == valid_short_hl

    def test_existing_valid_hindi_key_points_preserved_when_headline_is_dangling(self, monkeypatch):
        from pipeline import content as pc

        monkeypatch.setattr(pc, "polish_with_ai", lambda text, raw_facts="": text)
        monkeypatch.setattr(pc, "extract_static_facts", lambda item: {})
        monkeypatch.setattr(pc, "_prefill_body_translation_cache", lambda *a, **kw: 0)

        valid_kp = "सरकार ने किसानों को 500 करोड़ रुपये की सिंचाई सहायता प्रदान की।"

        def fake_translate(text, task="general"):
            if task == "headline":
                return ("लागत लगभग 500 करोड़ रुपये", "ai_translator", 1.0)
            return (valid_kp, "ai_translator", 1.0)

        monkeypatch.setattr(pc, "translate_with_ai_or_fallback", fake_translate)
        stats = {
            "total_items": 1, "ai_passed": 0, "ai_failed": 0,
            "deterministic_fallback": 0, "untranslated": 0, "skipped_items": 0,
        }
        entry = pc._build_entry({
            "event_id": "ev_keep_valid_kps",
            "headline_en": "Government approves 500 crore rupee package for farmers",
            "raw_facts": "Government provides Rs 500 crore irrigation assistance to farmers across states.",
            "source_name": "PIB",
            "source_url": "https://pib.gov.in/test_kps",
            "source_tier": "tier1",
            "is_verified": True,
            "provenance_verified": True,
            "verification_mode": "live",
        }, stats)

        assert entry is not None
        assert entry["headline_hi"] == ""
        assert entry["key_points_hi"] == [valid_kp]
        assert entry["summary_hi"] == valid_kp

    def test_stage12_reserve_exhaustion_numeric_dangling_headline_cannot_leak_into_pdf(self, tmp_path, monkeypatch):
        import json as _json
        import pymupdf
        import src.generate_pdf as gp
        from pipeline import content as pc

        spec = importlib.util.spec_from_file_location("dec01_s12_num_mod", str(ROOT / "agents" / "12_content_editor.py"))
        s12 = importlib.util.module_from_spec(spec)
        sys.modules["dec01_s12_num_mod"] = s12
        spec.loader.exec_module(s12)  # type: ignore[union-attr]

        monkeypatch.setattr(pc, "polish_with_ai", lambda text, raw_facts="": text)
        monkeypatch.setattr(pc, "extract_static_facts", lambda item: {})
        monkeypatch.setattr(pc, "_prefill_headline_translation_cache", lambda *a, **kw: 0)
        monkeypatch.setattr(pc, "_prefill_body_translation_cache", lambda *a, **kw: 0)

        dangling_num_hl = "लागत लगभग 500 करोड़ रुपये"

        def fake_translate(text, task="general"):
            if task == "headline":
                return (dangling_num_hl, "ai_translator", 1.0)
            return ("किसानों के लिए।", "ai_translator", 1.0)

        monkeypatch.setattr(pc, "translate_with_ai_or_fallback", fake_translate)
        monkeypatch.setenv("DRY_RUN", "0")
        monkeypatch.setenv("MIN_VERIFIED_COUNT", "1")

        sel_path = tmp_path / "selected.json"
        out_path = tmp_path / "content.json"
        sel_path.write_text(
            _json.dumps({
                "items": [{
                    "event_id": "ev_exhausted_num",
                    "category": "Agriculture",
                    "headline_en": "Government approves 500 crore rupee irrigation development project",
                    "raw_facts": "Government approves Rs 500 crore irrigation development project across farming districts.",
                    "source_name": "PIB",
                    "source_url": "https://pib.gov.in/exhaust_num",
                    "source_tier": "tier1",
                    "is_verified": True,
                    "provenance_verified": True,
                    "verification_mode": "live",
                }],
                "reserves": [],
            }),
            encoding="utf-8",
        )

        class _Ctx:
            job_id = "daily_2026-12-02"
            job_type = "daily"
            job_date = "2026-12-02"

            def find_input(self, name):
                return sel_path if name == "selected" else None

            def output_path(self, name):
                return out_path

        monkeypatch.setattr("pipeline.agent_context.get_context", lambda: _Ctx())
        assert s12.main() == 0

        built = _json.loads(out_path.read_text(encoding="utf-8"))
        assert len(built["items"]) == 1
        assert built["items"][0]["headline_hi"] == ""
        assert built["items"][0]["key_points_hi"] == []
        assert built["items"][0]["summary_hi"] == ""

        mcq = [{
            "event_id": "ev_exhausted_num",
            "q_num": 1,
            "question_en": "Which sector receives the Rs 500 crore irrigation project?",
            "question_hi": "किस क्षेत्र को 500 करोड़ रुपये की सिंचाई परियोजना मिली है?",
            "options": ["Agriculture", "Aviation", "Mining", "Telecom", "Tourism"],
            "options_hi": ["कृषि", "विमानन", "खनन", "दूरसंचार", "पर्यटन"],
            "correct": "A",
            "explanation_en": "Agriculture sector receives irrigation project funding.",
            "explanation_hi": "कृषि क्षेत्र को सिंचाई परियोजना के लिए धनराशि स्वीकृत हुई है।",
        }]
        pdf_out = tmp_path / "exhausted_num.pdf"
        gp.generate_pdf(built, mcq, output_path=str(pdf_out), date_str="2026-12-02")

        with pymupdf.open(str(pdf_out)) as doc:
            pdf_text = "\n".join(p.get_text() for p in doc)
        assert dangling_num_hl not in pdf_text
        assert "के लिए।" not in pdf_text

        qa = _load_qa19()
        rep = qa.QAReport(str(pdf_out))
        qa.check_editorial_quality(rep, pdf_text)
        assert not any(i.code == "truncated_dangling_sentence" for i in rep.issues)
