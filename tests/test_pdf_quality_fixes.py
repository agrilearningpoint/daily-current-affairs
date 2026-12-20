# -*- coding: utf-8 -*-
"""Regression tests for Dec 17 PDF quality fixes (PR #51 final reconciliation)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline import ai_translator, content, content_sanitizer as cs, hindi_editor  # noqa: E402


def test_rejects_bengali_and_other_indic_scripts_in_hindi_validation():
    en = "The European Union represents a large market for Indian textiles."
    mixed_hi = "यूरोपीय संघ भारतीय वस्त्रों के लिए एक বড় बाजार है।"
    passed, _conf, issues = ai_translator._validate(en, mixed_hi)
    assert passed is False
    assert any("non-Devanagari" in i for i in issues)

    rev = hindi_editor.review_hindi_line(en, mixed_hi)
    assert rev["ok"] is False
    assert rev["critical"] is True
    assert "mixed_indic_script" in rev["issues"]


def test_trailing_publisher_and_ellipsis_stripped_without_hurting_source_label():
    raw = "GOBARdhan Scheme attracts investment of over Rs 5,000 crore Press Information Bureau…"
    cleaned = cs.clean_line(raw)
    assert "Press Information Bureau" not in cleaned
    assert not cleaned.endswith("…")
    assert cleaned.endswith(".")

    attributed = "Source: Press Information Bureau"
    assert cs.strip_source_fragments(attributed) == attributed


def test_extract_key_points_keeps_complete_260_char_sentence_without_ellipsis():
    long_sentence = (
        "India and the European Union concluded their landmark trade negotiations in New Delhi, "
        "agreeing to phase out tariffs on 92 percent of industrial goods while establishing "
        "dedicated geographical indication protections for agricultural products across 28 Indian states."
    )
    assert 220 < len(long_sentence) <= 320
    pts = content.extract_key_points({
        "headline_en": "India-EU trade deal concluded in New Delhi",
        "raw_facts": long_sentence,
    })
    assert pts[0] == long_sentence
    assert not any(p.endswith(("…", "...")) for p in pts)


def test_is_shallow_flags_headline_echo_without_body():
    echo_item = {
        "headline_en": "India and Russia hold 3rd Joint Working Group meeting on Tourism in New Delhi",
        "raw_facts": "India and Russia hold 3rd Joint Working Group meeting on Tourism in New Delhi | DD News DD News",
        "article_evidence": None,
    }
    assert cs.is_shallow(echo_item) is True

    rich_item = {
        "headline_en": "India and Russia hold 3rd Joint Working Group meeting on Tourism in New Delhi",
        "raw_facts": (
            "India and Russia hold 3rd Joint Working Group meeting on Tourism in New Delhi. "
            "Both delegations agreed to simplify e-visa procedures, launch direct charter corridors, "
            "and boost bilateral tourist arrivals to 500,000 annually by 2028."
        ),
        "article_evidence": None,
    }
    assert cs.is_shallow(rich_item) is False


def test_stage12_replaces_headline_only_primary_with_full_body_reserve(monkeypatch, tmp_path):
    import json
    from pipeline import agent_context
    (ROOT / "logs").mkdir(exist_ok=True)
    spec = importlib.util.spec_from_file_location("stage12_mod", str(ROOT / "agents" / "12_content_editor.py"))
    import sys
    mod = importlib.util.module_from_spec(spec)
    sys.modules["qa19_wrap_test"] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]

    sel_dir = tmp_path / "selected"
    con_dir = tmp_path / "content"
    sel_dir.mkdir(parents=True, exist_ok=True)
    con_dir.mkdir(parents=True, exist_ok=True)
    sel_path = sel_dir / "daily_2026-12-17.json"
    con_path = con_dir / "daily_2026-12-17.json"

    primary_echo = {
        "event_id": "echo-1",
        "category": "National",
        "headline_en": "India and Russia hold tourism meeting",
        "raw_facts": "India and Russia hold tourism meeting | DD News",
        "source_name": "DD News",
        "source_url": "https://ddnews.gov.in/echo-1",
        "is_verified": True,
        "provenance_verified": True,
        "verification_mode": "live",
        "shallow_source": True,
    }
    primary_ok = {
        "event_id": "ok-1",
        "category": "Economy",
        "headline_en": "RBI retains repo rate at 6.5 percent",
        "raw_facts": "The Monetary Policy Committee voted 4-2 to hold the benchmark repo rate steady at 6.5 percent amid stable core inflation.",
        "source_name": "PIB",
        "source_url": "https://pib.gov.in/ok-1",
        "is_verified": True,
        "provenance_verified": True,
        "verification_mode": "live",
        "shallow_source": False,
    }
    reserve_rich = {
        "event_id": "res-1",
        "category": "Agriculture",
        "headline_en": "NABARD launches rural credit fund in Assam",
        "raw_facts": "NABARD launched a Rs 2,500 crore rural credit fund in Guwahati to support farmer producer organisations across eight northeastern states.",
        "source_name": "PIB",
        "source_url": "https://pib.gov.in/res-1",
        "is_verified": True,
        "provenance_verified": True,
        "verification_mode": "live",
        "shallow_source": False,
    }
    sel_path.write_text(json.dumps({"items": [primary_echo, primary_ok], "reserves": [reserve_rich]}), encoding="utf-8")

    class FakeCtx:
        job_id = "daily_2026-12-17"
        job_type = "daily"
        job_date = "2026-12-17"
        def find_input(self, kind):
            return sel_path if kind == "selected" else None
        def output_path(self, kind):
            return con_path if kind == "content" else tmp_path / f"{kind}.json"

    monkeypatch.setattr(agent_context, "get_context", lambda: FakeCtx())
    monkeypatch.setattr(content, "_prefill_headline_translation_cache", lambda *_a, **_k: 0)
    monkeypatch.setattr(content, "_prefill_body_translation_cache", lambda *_a, **_k: 0)
    monkeypatch.setattr(content, "polish_with_ai", lambda text, *_a, **_k: text)
    monkeypatch.setattr(content, "clean_hindi_editorial", lambda text: text)
    monkeypatch.setattr(content, "_TRANSLATION_CACHE", {})
    monkeypatch.setattr(
        content,
        "translate_with_ai_or_fallback",
        lambda text, task="general": ("यह पूर्ण और सत्यापित समाचार विवरण है (6.5, 2500)।", "ai_translator", 0.99),
    )
    monkeypatch.setenv("DRY_RUN", "0")
    monkeypatch.setenv("ALP_ALLOW_FALLBACK_TRANSLATION", "0")
    monkeypatch.setenv("EDITION_TARGET_COUNT", "2")
    monkeypatch.setenv("EDITION_SPARES_COUNT", "1")

    assert mod.main() == 0
    out_content = json.loads(con_path.read_text(encoding="utf-8"))
    assert [it["event_id"] for it in out_content["items"]] == ["res-1", "ok-1"]
    assert [it["event_id"] for it in out_content["reserve_items"]] == ["echo-1"]


def test_dangling_sentence_allows_hindi_line_wrap_into_currency_amount():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "agents" / "19_pdf_qa.py"
    spec = importlib.util.spec_from_file_location("qa19_wrap_test", path)
    import sys
    mod = importlib.util.module_from_spec(spec)
    sys.modules["qa19_wrap_test"] = mod
    spec.loader.exec_module(mod)

    rep = mod.QAReport(pdf_path="weekly.pdf", checked_at="2026-12-20T05:10:00Z")
    wrapped = (
        "ईयू एफटीए ने भारतीय व्यवसायों, श्रमिकों और पेशेवरों के लिए\n"
        "$2.8 ट्रिलियन यूरोपीय आयात बाजार खोल दिया"
    )
    mod._check_truncated_dangling_sentences(wrapped, rep)
    assert rep.passed is True
    assert not any(i.code == "truncated_dangling_sentence" for i in rep.issues)
