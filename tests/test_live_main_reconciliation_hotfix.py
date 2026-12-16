# -*- coding: utf-8 -*-
"""Regression & integration suite for Live-Main Reconciliation & Universal Exam Magazine Hotfix."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
from reportlab.lib.pagesizes import A4, letter as LETTER

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_qa19():
    name = "qa19_reconciliation_test"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, str(ROOT / "agents" / "19_pdf_qa.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


# =============================================================================
# Phase 2 & 3 (D1 / D2): Dangling ellipsis vs valid internal Hindi clauses
# =============================================================================
class TestD1D2ContextAwareRepairAndQA:
    @pytest.mark.parametrize(
        "broken",
        [
            "…के लिए।",
            "…की योजना।",
            "…जिसके कारण।",
            "योजना की लागत लगभग रुपये।",
        ],
    )
    def test_d1_rejects_broken_ellipsis_and_rupee_fragments(self, broken):
        from pipeline.content_sanitizer import repair_dangling_sentence

        assert repair_dangling_sentence(broken, drop_if_unrepairable=True) == ""

    @pytest.mark.parametrize(
        "valid_text",
        [
            "किसानों के लिए नई योजना शुरू की गई है।",
            "यह एक अच्छी योजना है।",
            "सरकार ने सिंचाई के लिए 500 करोड़ रुपये।",
            "जिसके कारण कृषि निर्यात में 18 प्रतिशत की वृद्धि हुई।",
        ],
    )
    def test_d1_preserves_valid_hindi_sentences_and_numeric_tails(self, valid_text):
        from pipeline.content_sanitizer import repair_dangling_sentence

        repaired = repair_dangling_sentence(valid_text, drop_if_unrepairable=False)
        assert repaired == valid_text

    def test_d1_never_replaces_hindi_fragment_with_english_headline(self):
        from pipeline.content_sanitizer import repair_dangling_sentence

        out = repair_dangling_sentence(
            "योजना की लागत लगभग रुपये",
            fallback_title="Union Cabinet approves Rs 500 crore agriculture scheme",
            drop_if_unrepairable=False,
        )
        assert "Union Cabinet" not in out

    @pytest.mark.parametrize(
        "valid_pdf_text",
        [
            "किसानों के लिए नई योजना शुरू की गई है।\n",
            "सरकार ने 5 लाख रुपये\nकी योजना शुरू की।\n",
            "केंद्र ने 500 करोड़ रुपये।\n",
        ],
    )
    def test_d2_qa_no_false_positive_on_valid_hindi_and_wraps(self, valid_pdf_text):
        qa19 = _load_qa19()
        rep = qa19.QAReport("valid.pdf")
        qa19._check_truncated_dangling_sentences(valid_pdf_text, rep)
        assert not [i for i in rep.issues if i.code == "truncated_dangling_sentence"]

    @pytest.mark.parametrize(
        "bad_pdf_text",
        [
            "…के लिए।\n",
            "…की योजना।\n",
            "…जिसके कारण।\n",
            "The project worth around Rs.\nNext headline",
            "योजना की लागत लगभग रुपये।\n",
        ],
    )
    def test_d2_qa_flags_real_truncated_fragments(self, bad_pdf_text):
        qa19 = _load_qa19()
        rep = qa19.QAReport("bad.pdf")
        qa19._check_truncated_dangling_sentences(bad_pdf_text, rep)
        assert [i for i in rep.issues if i.code == "truncated_dangling_sentence"]


# =============================================================================
# Phase 4 (N1): HTML, script/iframe, javascript:, window.print(), URLs, tokens
# =============================================================================
class TestN1UntrustedMarkupAndSourceSeparation:
    def test_strip_untrusted_markup_removes_scripts_iframes_js_print_and_long_tokens(self):
        from pipeline.content_sanitizer import strip_untrusted_markup
        from pipeline.content import sanitize_text

        long_slug = "https://example.com/" + ("very_long_tracking_slug_" * 4) + "?utm_source=x&fbclid=123"
        raw = (
            '<script>alert("xss")</script><iframe src="https://evil.test"></iframe>'
            '<style>.hide{display:none}</style>'
            'RBI kept **repo rate** at [5.25%](javascript:void(0)) window.print(); '
            '![photo](https://cdn.example.com/a_(1).jpg) '
            f'[embed]video[/embed] {long_slug} '
            'and verylongunbrokengarbagetokenwithoutanybreaks1234567890abcdefghijklmnop '
            'unchanged fact remains.'
        )
        cleaned = strip_untrusted_markup(raw)
        assert "<script" not in cleaned.lower()
        assert "<iframe" not in cleaned.lower()
        assert "<style" not in cleaned.lower()
        assert "javascript:" not in cleaned.lower()
        assert "window.print" not in cleaned.lower()
        assert "![" not in cleaned
        assert "utm_source" not in cleaned
        assert "verylongunbrokengarbagetoken" not in cleaned
        assert "**" not in cleaned
        assert "RBI kept repo rate at 5.25%" in cleaned
        assert "unchanged fact remains." in cleaned
        assert sanitize_text(raw) == cleaned

    def test_qa19_flags_leaked_n1_markup(self):
        qa19 = _load_qa19()
        rep = qa19.QAReport("leak.pdf")
        qa19.check_editorial_quality(rep, "RBI report window.print(); <script>x</script>")
        assert any(i.code == "untrusted_markup_leakage" for i in rep.issues)

    def test_build_entry_keeps_source_url_separate_from_cleaned_prose(self, monkeypatch):
        from pipeline import content as pc

        monkeypatch.setattr(pc, "polish_with_ai", lambda text, raw_facts="": text)
        monkeypatch.setattr(pc, "extract_static_facts", lambda item: {})
        monkeypatch.setattr(pc, "_prefill_body_translation_cache", lambda *a, **kw: 0)
        monkeypatch.setattr(
            pc,
            "translate_with_ai_or_fallback",
            lambda text, task="general": ("सरकार ने किसानों के लिए नई सिंचाई योजना शुरू की।", "ai_translator", 1.0),
        )
        entry = pc._build_entry(
            {
                "event_id": "ev_n1_sep",
                "headline_en": "Centre launches irrigation scheme <script>x()</script>",
                "raw_facts": (
                    "The Ministry of Agriculture launched a nationwide irrigation scheme "
                    "with window.print() and https://tracking.example.com/a?utm_medium=rss across districts."
                ),
                "source_name": "PIB",
                "source_url": "https://pib.gov.in/PressReleasePage.aspx?PRID=2001",
                "source_tier": "tier1",
                "is_verified": True,
                "provenance_verified": True,
                "verification_mode": "live",
            },
            {"total_items": 1, "ai_passed": 0, "ai_failed": 0, "deterministic_fallback": 0, "untranslated": 0, "skipped_items": 0},
        )
        assert entry is not None
        assert entry["source_url"] == "https://pib.gov.in/PressReleasePage.aspx?PRID=2001"
        assert entry["source"]["url"] == "https://pib.gov.in/PressReleasePage.aspx?PRID=2001"
        assert "<script" not in entry["headline_en"]
        assert "window.print" not in entry["detailed_explanation_en"]
        assert "utm_medium" not in entry["detailed_explanation_en"]


# =============================================================================
# Phase 5 & 6: ZWJ/ZWNJ Hard Wrap, Page-Size Policy & A4 Benchmark
# =============================================================================
class TestPhase5And6HindiSafetyAndPageSize:
    def test_resolve_pagesize_policy(self):
        import src.generate_pdf as gp

        assert gp.resolve_pagesize("A4") == A4
        assert gp.resolve_pagesize("") == A4
        assert gp.resolve_pagesize("LETTER") == LETTER
        assert gp.PAGE_SIZE_TUPLE == A4

    def test_hard_wrap_with_zwj_zwnj_never_orphans_combining_marks(self):
        import src.generate_pdf as gp

        fpath = str(Path(gp.FONTS_DIR) / "Mukta-Regular.ttf")
        long_zwj = ("अंतर्राष्ट्रीय\u200dकृषि\u200cअनुसंधानपरिषदएवंग्रामीणविकास") * 3
        img, lines, _, _ = gp._render_hindi_hb_ft(
            text=long_zwj,
            font_path=fpath,
            font_size_pt=11.25,
            width_px=260,
            avail_w_px=220,
            left_padding_mm=0.0,
            color_rgb=(15, 23, 42),
            bg_rgb=(255, 255, 255),
            line_spacing=1.35,
            align="left",
            dpi=200,
        )
        assert len(lines) >= 2
        assert "".join("".join(ln.split()) for ln in lines) == long_zwj
        for ln in lines:
            assert ln[0] not in "\u093e\u093f\u0940\u0941\u0942\u0947\u0948\u094b\u094c\u094d\u0902\u200c\u200d"


# =============================================================================
# Phase 7 & 8: Article og:image propagation, Magazine Revision & Homework
# =============================================================================
class TestPhase7And8IntegrationAndMagazine:
    def test_extract_article_propagates_og_image_to_patch_and_news_images(self):
        from pipeline import article_fetcher as af
        from pipeline import news_images as ni

        html = (
            '<html><head><title>Farm Boost</title>'
            '<meta property="og:image" content="https://pib.gov.in/WriteReadData/userfiles/image/farm123.jpg">'
            '</head><body><article>'
            '<p>The Ministry of Agriculture launched a Rs 1200 crore soil health expansion across 15 states.</p>'
            '<p>Officials confirmed digital soil testing labs will serve over 25 lakh farmers this season.</p>'
            '</article></body></html>'
        )
        ex = af.extract_article(html, "https://pib.gov.in/PressReleasePage.aspx?PRID=999")
        assert ex["image_url"] == "https://pib.gov.in/WriteReadData/userfiles/image/farm123.jpg"

        recs = [{
            "story_id": "s1",
            "status": "FULL_ARTICLE",
            "text": ex["text"],
            "rss_evidence_chars": 10,
            "evidence_chars": len(ex["text"]),
            "quality": 0.9,
            "method": "direct",
            "final_url": "https://pib.gov.in/PressReleasePage.aspx?PRID=999",
            "image_url": ex["image_url"],
        }]
        patches = af.build_patches(recs, {"text_cap": 3000})
        ev = patches["s1"]["article_evidence"]
        assert ev["image_url"] == "https://pib.gov.in/WriteReadData/userfiles/image/farm123.jpg"

        item = {"source_url": "https://news.google.com/articles/abc", "article_evidence": ev}
        assert ni._item_page_url(item) == "https://pib.gov.in/PressReleasePage.aspx?PRID=999"

    def test_universal_magazine_renders_previous_revision_and_homework_cleanly(self, tmp_path):
        import fitz
        import src.generate_pdf as gp
        from tests.fixtures.bilingual_sample import build_sample_content, build_sample_mcqs

        qa19 = _load_qa19()
        content = build_sample_content()
        content["previous_revision"] = [
            {
                "en": f"Previous verified revision item {i}: NABARD sanctioned rural credit expansion.",
                "hi": f"पिछला सत्यापित रिवीजन बिंदु {i}: नाबार्ड ने ग्रामीण ऋण विस्तार को मंजूरी दी।",
            }
            for i in range(1, 11)
        ]
        content["homework_questions"] = [
            {
                "en": "Which ministry administers the PM-KISAN income support scheme?",
                "hi": "पीएम-किसान आय सहायता योजना किस मंत्रालय द्वारा संचालित की जाती है?",
            },
            {
                "en": "In which year was NABARD established?",
                "hi": "नाबार्ड की स्थापना किस वर्ष हुई थी?",
            },
        ]
        mcqs = build_sample_mcqs()
        out = tmp_path / "magazine_upgrade.pdf"
        gp.generate_pdf(content, mcqs, output_path=str(out), date_str="2026-12-14")

        with fitz.open(str(out)) as doc:
            text = "\n".join(p.get_text() for p in doc)
        assert "PREVIOUS CLASS REVISION" in text
        assert "पिछली कक्षा का रिवीजन" in text
        assert "HOMEWORK PRACTICE TASKS" in text
        assert "Practice Task 1:" in text and "Practice Task 2:" in text

        mcq_count, answer_count, dup_count = qa19.compute_mcq_stats(text)
        assert mcq_count >= len(mcqs)
        assert answer_count == mcq_count
        assert dup_count == 0


class TestPhase13ProductionReadinessFixes:
    """Bounded P0/P2 fixes verified during final production readiness audit."""

    def test_requirements_declares_pyyaml(self):
        reqs = (ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
        assert "pyyaml" in reqs

    def test_period_pdf_toc_never_orphans_section_heading(self, tmp_path):
        import re
        import fitz
        from src.period_pdf import generate_period_pdf

        cats = ["National", "International", "Economy", "Defence & Science"]
        items = []
        idx = 0
        for ci, cat in enumerate(cats):
            count = 5 if ci < 3 else 4
            for _j in range(count):
                idx += 1
                items.append({
                    "event_id": f"toc_{idx}",
                    "category": cat,
                    "headline_en": f"Policy update {idx} for {cat} sector agricultural growth and rural infrastructure development",
                    "headline_hi": f"{cat} क्षेत्र के लिए नीति अद्यतन {idx}",
                    "summary_en": f"Summary of policy update {idx} for competitive exams.",
                    "summary_hi": f"नीति अद्यतन {idx} का सारांश।",
                    "key_points_en": [f"Key point {idx} supports rural productivity and farmers."],
                    "key_points_hi": [f"मुख्य बिंदु {idx} ग्रामीण उत्पादकता का समर्थन करता है।"],
                    "source": {"name": "PIB", "url": f"https://pib.gov.in/{idx}", "date": "2026-11-30"},
                })
        content = {
            "job": {"id": "monthly_2026-11-30", "type": "monthly", "date": "2026-11-30", "date_display": "November 2026"},
            "items": items,
        }
        out = tmp_path / "monthly_toc_orphan_check.pdf"
        generate_period_pdf(content, [], output_path=str(out), date_str="2026-11-30")

        with fitz.open(str(out)) as doc:
            for page in doc:
                lines = [ln.strip() for ln in page.get_text("text").splitlines() if ln.strip()]
                content_lines = [
                    ln for ln in lines
                    if not ln.startswith(("AGRI LEARNING POINT", "YouTube", "Page "))
                ]
                if "CONTENTS" in content_lines or any(re.match(r"^[A-Z][A-Z &]+\(\d+\)$", ln) for ln in content_lines):
                    last = content_lines[-1] if content_lines else ""
                    assert not re.match(r"^[A-Z][A-Z &]+\(\d+\)$", last), (
                        f"Orphan TOC section heading at bottom of page {page.number + 1}: {last!r}"
                    )

    def test_ai_router_redacts_provider_key_in_http_error_log(self, caplog, monkeypatch):
        from unittest.mock import MagicMock, patch
        import pipeline.ai_router as ar

        secret = "gsk_supersecretkey987654321"
        monkeypatch.setenv("GROQ_API_KEY", secret)
        p = ar.Provider(
            name="groq",
            url="https://api.groq.com/openai/v1/chat/completions",
            key=secret,
            model="llama-3.3-70b-versatile",
            priority=20,
            rpm_limit=30,
            rpd_limit=1000,
            models=["llama-3.3-70b-versatile"],
            key_slots=[secret],
        )
        resp = MagicMock(status_code=503, text=f"upstream failed Bearer {secret}", headers={})
        resp.json.side_effect = ValueError("not json")
        ar.reset()
        ar.clear_cache()
        with caplog.at_level("WARNING"):
            with patch.object(ar, "_get_providers", return_value=[p]), patch("requests.post", return_value=resp):
                out = ar.route("hello", task="general")
        assert out is None
        assert secret not in caplog.text
        assert "[REDACTED]" in caplog.text

