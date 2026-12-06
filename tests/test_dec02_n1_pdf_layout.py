# -*- coding: utf-8 -*-
"""Regression and adversarial tests for Dec 2 N1 (PDF splitting, glyphs, media, LOW #1)."""
from __future__ import annotations

import builtins
import hashlib
import importlib.util
import logging
import os
import sys
from pathlib import Path

import pytest
from reportlab.platypus import SimpleDocTemplate

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import src.generate_pdf as gp  # noqa: E402


def _shaping_available() -> bool:
    try:
        import freetype  # noqa: F401
        import uharfbuzz  # noqa: F401
        return True
    except ImportError:
        from PIL import features
        return bool(features.check("raqm"))


needs_shaping = pytest.mark.skipif(not _shaping_available(), reason="no Devanagari shaping backend")


def _load_qa19():
    name = "dec02_qa19_mod"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, str(ROOT / "agents" / "19_pdf_qa.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def _count_ink_pixels(pil_img, bg_rgb=(255, 255, 255)) -> int:
    raw = pil_img.tobytes()
    if pil_img.mode == "RGBA":
        return sum(1 for a in raw[3::4] if a > 8)
    r0, g0, b0 = bg_rgb
    return sum(
        1
        for i in range(0, len(raw), 3)
        if abs(raw[i] - r0) > 6 or abs(raw[i + 1] - g0) > 6 or abs(raw[i + 2] - b0) > 6
    )


# =============================================================================
# N1: Recursive flowable splitting, pixel conservation, k=n-1 clamp & RoundedBox
# =============================================================================
class TestDec02N1FlowableSplitting:
    @needs_shaping
    def test_hindi_flowable_splits_with_pil_band_and_clamps_k(self):
        long_hi = " ".join(
            [f"कृषि मंत्रालय ने किसानों की आय बढ़ाने और सिंचाई विस्तार के लिए नई योजना चरण {i} लागू की।" for i in range(1, 16)]
        )
        flow = gp.render_hindi_flowable(long_hi, font_size_pt=11.25, width_pt=460.0)
        assert isinstance(flow, gp._HindiTextFlowable)
        assert flow._pil is not None
        orig_ink = _count_ink_pixels(flow._pil)
        lines = flow.layer["lines"]
        n = len(lines)
        assert n >= 4

        _, full_h = flow.wrap(460.0, 2000.0)
        parts_edge = flow.split(460.0, full_h - 0.5)
        assert len(parts_edge) == 2
        top, bot = parts_edge
        assert len(top.layer["lines"]) <= n - 1
        assert len(bot.layer["lines"]) >= 1
        assert len(top.layer["lines"]) + len(bot.layer["lines"]) == n
        assert top._pil is not None and bot._pil is not None
        assert _count_ink_pixels(top._pil) + _count_ink_pixels(bot._pil) == orig_ink

    @needs_shaping
    def test_recursive_split_preserves_mukta_conjuncts_and_diacritic_pixels(self):
        # Packed with deep lower matras (ृ, ू, ु) and tall upper reph/anusvara diacritics
        rich_hi = " ".join(
            [f"कृषि अनुसंधान प्रूफ सृजन पूंजी आपूर्ति क्षत्रीय शृंखला प्रणाली क्रमांक {i} में संवर्द्धन हुआ।" for i in range(1, 35)]
        )
        flow = gp.render_hindi_flowable(rich_hi, font_size_pt=11.25, width_pt=440.0)
        assert isinstance(flow, gp._HindiTextFlowable) and flow._pil is not None
        orig_ink = _count_ink_pixels(flow._pil)
        orig_tokens = " ".join(flow.layer["lines"]).split()

        # Recursively split into ~160pt slices (simulating 3+ page/frame splits)
        slices = []
        queue = [flow]
        while queue:
            cur = queue.pop(0)
            _, h = cur.wrap(440.0, 2000.0)
            if h > 160.0 and len(cur.layer["lines"]) >= 2:
                parts = cur.split(440.0, 160.0)
                if len(parts) == 2:
                    queue.insert(0, parts[1])
                    queue.insert(0, parts[0])
                    continue
            slices.append(cur)

        assert len(slices) >= 3
        assert sum(_count_ink_pixels(s._pil) for s in slices) == orig_ink
        split_tokens = [tok for s in slices for tok in " ".join(s.layer["lines"]).split()]
        assert split_tokens == orig_tokens

    @needs_shaping
    def test_giant_hindi_flowable_and_rounded_box_build_across_three_a4_pages(self, tmp_path):
        import fitz
        long_hi = " ".join(
            [f"सरकार ने राष्ट्रीय कृषि विकास कार्यक्रम चरण {i} के तहत {i * 10} करोड़ रुपये स्वीकृत किए।" for i in range(1, 140)]
        )
        flow = gp.render_hindi_flowable(long_hi, font_size_pt=11.25, width_pt=gp.PRINT_W - 24)
        expected_words = [w for w in " ".join(flow.layer["lines"]).split()]
        box = gp.RoundedBox([flow])
        out = tmp_path / "split_3pages.pdf"
        doc = SimpleDocTemplate(str(out), pagesize=gp.A4, leftMargin=30, rightMargin=30, topMargin=62, bottomMargin=44)
        doc.build([box])
        with fitz.open(str(out)) as pdf:
            assert pdf.page_count >= 3
            extracted = " ".join(p.get_text() for p in pdf).split()
            # Every token rendered in the original flowable must survive splitting without duplication/loss
            assert extracted.count("सरकार") == expected_words.count("सरकार")
            assert extracted.count("राष्ट्रीय") == expected_words.count("राष्ट्रीय")


# =============================================================================
# N1: Hard breaks & preservation of Hindi/non-whitespace tokens
# =============================================================================
class TestDec02N1HardBreaksAndTokens:
    @needs_shaping
    def test_render_hindi_flowable_preserves_intentional_newlines_without_blank_lines(self):
        flow = gp.render_hindi_flowable("पहली पंक्ति\nदूसरी पंक्ति\n\nतीसरी पंक्ति", font_size_pt=11.25, width_pt=460.0)
        assert isinstance(flow, gp._HindiTextFlowable)
        assert flow.layer["lines"] == ["पहली पंक्ति", "दूसरी पंक्ति", "तीसरी पंक्ति"]

        # Whereas _clean_text_for_display continues flattening RSS prose newlines
        assert gp._clean_text_for_display("पहली पंक्ति\nदूसरी पंक्ति") == "पहली पंक्ति दूसरी पंक्ति"

    @needs_shaping
    def test_hard_breaks_preserve_all_non_whitespace_tokens_and_width(self):
        fpath = os.path.join(gp.FONTS_DIR, "Mukta-Regular.ttf")
        long_deva_token = "अंतर्राष्ट्रीयकृषिअनुसंधानपरिषदएवंग्रामीणविकासपरियोजना" * 2
        text = f"पहली पंक्ति\n{long_deva_token} अगली"
        img, lines, _, _ = gp._render_hindi_hb_ft(
            text=text,
            font_path=fpath,
            font_size_pt=11.25,
            width_px=300,
            avail_w_px=260,
            left_padding_mm=0.0,
            color_rgb=(15, 23, 42),
            bg_rgb=(255, 255, 255),
            line_spacing=1.35,
            align="left",
            dpi=200,
        )
        assert img.width == 300
        assert len(lines) >= 3
        assert lines[0] == "पहली पंक्ति"
        assert "".join("".join(ln.split()) for ln in lines) == "".join(text.split())
        for ln in lines:
            assert ln[0] not in "\u093e\u093f\u0940\u0941\u0942\u0947\u0948\u094b\u094c\u094d\u0902"


# =============================================================================
# N1 & LOW #1: Markdown media nested-paren URLs + options_hi / explanation_hi
# =============================================================================
class TestDec02N1MediaStrippingAndLow1:
    def test_strip_markdown_media_nested_parentheses_and_preserves_emphasis(self):
        assert not hasattr(gp, "strip_markdown_emphasis")
        raw_wiki = (
            "Note (50% target): ![caption](https://en.wikipedia.org/wiki/Foo_(bar)) "
            "**MSP** report [Foo Bar](https://en.wikipedia.org/wiki/Foo_(bar)) "
            "and [video](https://cdn.example.com/clip_(hd).mp4) end."
        )
        cleaned = gp.strip_markdown_media(raw_wiki)
        assert ")" not in cleaned.replace("(50% target)", "")
        assert "(50% target)" in cleaned
        assert "**MSP**" in cleaned
        assert "Foo Bar" in cleaned
        assert "![" not in cleaned
        assert "https://" not in cleaned

    def test_low1_options_hi_and_secondary_mcq_explanation_hi_clean_media(self):
        m_opts = {
            "options": ["Option One", "Option Two"],
            "options_hi": [
                "विकल्प एक ![img](https://en.wikipedia.org/wiki/Foo_(bar))",
                "विकल्प दो [photo](https://cdn.example.com/b.png) [रिपोर्ट](https://pib.gov.in/2_(v1))",
            ],
        }
        opts = gp._bilingual_options(m_opts)
        assert opts[0] == ("Option One", "विकल्प एक")
        assert opts[1] == ("Option Two", "विकल्प दो रिपोर्ट")

        m_sec_hi = "दूसरी व्याख्या ![pic](https://en.wikipedia.org/wiki/Test_(hi)) किसानों के हित में है।"
        assert gp._hi_or_blank(m_sec_hi) == "दूसरी व्याख्या किसानों के हित में है।"

    @needs_shaping
    def test_secondary_mcq_explanation_hi_rendered_clean_in_pdf(self, tmp_path):
        import fitz
        content = {
            "job": {"id": "daily_2026-12-02", "type": "daily", "date_display": "2 December 2026"},
            "items": [{
                "event_id": "ev-sec-1",
                "category": "Agriculture",
                "headline_en": "Centre Launches Digital Soil Health Expansion Across Agricultural Districts",
                "headline_hi": "केंद्र ने कृषि जिलों में डिजिटल मृदा स्वास्थ्य विस्तार शुरू किया",
                "key_points_en": ["The mission covers 500 districts across India."],
                "key_points_hi": ["इस मिशन में भारत के 500 जिले शामिल हैं।"],
            }],
        }
        mcqs = [
            {
                "event_id": "ev-sec-1",
                "q_num": 1,
                "question_en": "How many districts are covered under the digital soil expansion?",
                "question_hi": "डिजिटल मृदा विस्तार के तहत कितने जिले शामिल हैं?",
                "options": ["250", "300", "400", "500", "600"],
                "options_hi": ["250", "300", "400", "500", "600"],
                "correct": "D",
                "explanation_en": "The mission covers 500 districts nationwide.",
                "explanation_hi": "यह मिशन देश भर के 500 जिलों को कवर करता है।",
            },
            {
                "event_id": "ev-sec-1",
                "q_num": 2,
                "question_en": "Which sector benefits from digital soil health expansion?",
                "question_hi": "डिजिटल मृदा स्वास्थ्य विस्तार से किस क्षेत्र को लाभ होता है?",
                "options": ["Agriculture ![bad](https://en.wikipedia.org/wiki/Agri_(1))", "Mining", "Aviation", "Shipping", "Textiles"],
                "options_hi": ["कृषि क्षेत्र ![img](https://en.wikipedia.org/wiki/Agri_(hi))", "खनन", "विमानन", "नौवहन", "वस्त्र"],
                "correct": "A",
                "explanation_en": "Farmers get soil nutrient cards.",
                "explanation_hi": "द्वितीयक व्याख्या ![media](https://en.wikipedia.org/wiki/Card_(2)) किसानों को मृदा कार्ड मिलते हैं।",
            },
        ]
        out = tmp_path / "sec_mcq.pdf"
        gp.generate_pdf(content, mcqs, output_path=str(out), date_str="2026-12-02")
        with fitz.open(str(out)) as doc:
            text = "\n".join(p.get_text() for p in doc)
        assert "![" not in text
        assert "wikipedia.org" not in text
        assert "द्वितीयक व्याख्या किसानों को मृदा कार्ड मिलते हैं।" in text
        assert "कृषि क्षेत्र" in text

    def test_missing_pdf_reader_logs_warning_in_page_count(self, tmp_path, monkeypatch, caplog):
        caplog.set_level(logging.WARNING, logger="src.generate_pdf")
        fake_pdf = tmp_path / "missing_readers.pdf"
        fake_pdf.write_bytes(b"not a pdf")
        real_import = builtins.__import__

        def blocked_import(name, *args, **kwargs):
            if name in ("fitz", "pypdf"):
                raise ImportError(f"blocked {name}")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", blocked_import)
        count = gp._pdf_page_count(str(fake_pdf))
        assert count == 0
        assert any("Unable to count PDF pages" in r.message for r in caplog.records if r.levelno == logging.WARNING)


# =============================================================================
# Synthetic Fixture A4 QA Slice (DRY_RUN fixture, NOT production edition validation)
# =============================================================================
class TestDec02A4FixtureQaSlice:
    @needs_shaping
    def test_dec02_a4_fixture_slice_passes_stage19(self, tmp_path):
        from tests.fixtures.bilingual_sample import build_sample_content, build_sample_mcqs

        content = build_sample_content()
        content["job"] = {"id": "daily_2026-12-02", "type": "daily", "date_display": "2 December 2026"}
        mcqs = build_sample_mcqs()
        out = tmp_path / "daily_2026-12-02_a4_fixture_slice.pdf"
        gp.generate_pdf(content, mcqs, output_path=str(out), date_str="2026-12-02")

        qa = _load_qa19()
        rep = qa.run_qa(out, min_mcq_count=len(mcqs), item_count=len(content["items"]), selected_items=content["items"])
        errors = [i for i in rep.issues if i.severity == "error"]
        assert rep.passed, f"Stage 19 failed: {[(i.code, i.message) for i in errors]}"
        assert 15 <= rep.page_count <= 45
        assert hashlib.sha256(out.read_bytes()).hexdigest()
