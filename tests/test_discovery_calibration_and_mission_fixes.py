"""Regression suite for discovery calibration, provenance, telemetry, router, and Hindi/period fixes."""
from __future__ import annotations

import importlib
import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace


# ---------------------------------------------------------------------------
# 1. Stage 11: Importance Memory Agent
# ---------------------------------------------------------------------------
def test_stage11_importance_memory_tracks_trends_and_preserves_reserves(tmp_path, monkeypatch):
    import pipeline.state as pstate
    import pipeline.store as pstore

    mem_dir = tmp_path / "memory"
    sel_dir = tmp_path / "selected"
    sco_dir = tmp_path / "scored"
    for d in (mem_dir, sel_dir, sco_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(pstate, "MEMORY_DIR", mem_dir)
    monkeypatch.setattr(pstate, "SELECTED_DIR", sel_dir)
    monkeypatch.setattr(pstate, "SCORED_DIR", sco_dir)

    recorded = []
    monkeypatch.setattr(
        pstore,
        "record_scores",
        lambda scored, job_id, selected_ids=None, selected_items=None: recorded.append(
            (len(scored), job_id, list(selected_ids or []))
        ),
    )

    m11 = importlib.import_module("agents.11_importance_memory")

    def _run_day(job_id: str, job_date: str, score: float):
        (sco_dir / f"{job_id}.json").write_text(
            json.dumps({"items": [{"event_id": "ev-1", "headline_en": "MSP Hike", "importance_score": score}]}),
            encoding="utf-8",
        )
        (sel_dir / f"{job_id}.json").write_text(
            json.dumps({
                "items": [{"event_id": "ev-1", "headline_en": "MSP Hike", "importance_score": score}],
                "reserves": [{"event_id": "ev-r1", "headline_en": "Reserve Story"}],
            }),
            encoding="utf-8",
        )
        ctx = {"job_date": job_date}
        ag = m11.Agent(job_id, "daily", ctx)
        ag.run()
        assert ag.verify() is True
        return json.loads((sel_dir / f"{job_id}.json").read_text(encoding="utf-8"))

    d1 = _run_day("daily_2026-11-28", "2026-11-28", 60)
    assert d1["items"][0]["trend"] == "NEW"
    assert d1["reserves"] == [{"event_id": "ev-r1", "headline_en": "Reserve Story"}]

    d2 = _run_day("daily_2026-11-29", "2026-11-29", 80)
    assert d2["items"][0]["trend"] == "RISING"

    d3 = _run_day("daily_2026-11-30", "2026-11-30", 70)
    assert d3["items"][0]["trend"] == "FALLING"

    d4 = _run_day("daily_2026-12-01", "2026-12-01", 80)
    assert d4["items"][0]["trend"] == "STEADY"
    assert len(recorded) == 4


def test_stage11_importance_memory_marks_failure_when_store_raises(tmp_path, monkeypatch):
    import pipeline.state as pstate
    import pipeline.store as pstore

    mem_dir = tmp_path / "memory"
    sel_dir = tmp_path / "selected"
    sco_dir = tmp_path / "scored"
    for d in (mem_dir, sel_dir, sco_dir):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(pstate, "MEMORY_DIR", mem_dir)
    monkeypatch.setattr(pstate, "SELECTED_DIR", sel_dir)
    monkeypatch.setattr(pstate, "SCORED_DIR", sco_dir)

    def _boom(*_a, **_kw):
        raise RuntimeError("disk full")

    monkeypatch.setattr(pstore, "record_scores", _boom)
    (sco_dir / "daily_2026-12-01.json").write_text(json.dumps({"items": []}), encoding="utf-8")
    (sel_dir / "daily_2026-12-01.json").write_text(
        json.dumps({"items": [{"event_id": "e1", "headline_en": "Test", "importance_score": 50}]}),
        encoding="utf-8",
    )
    m11 = importlib.import_module("agents.11_importance_memory")
    ctx = {"job_date": "2026-12-01"}
    ag = m11.Agent("daily_2026-12-01", "daily", ctx)
    ag.run()
    assert ag.verify() is False


# ---------------------------------------------------------------------------
# 2. Broadsheet Level 4 Tier 2 Provenance Recovery
# ---------------------------------------------------------------------------
def test_broadsheet_trusted_publisher_and_level4_tier2_provenance(monkeypatch):
    from pipeline import official_sources as os_mod
    fv04 = importlib.import_module("agents.04_fact_verification")
    monkeypatch.setenv("DRY_RUN", "0")
    monkeypatch.setenv("ALP_DISABLE_LLM_VERIFY", "1")
    monkeypatch.setenv("ALP_SERPER_CORROBORATE", "0")

    cases = [
        {
            "title": "RBI keeps repo rate unchanged at 6.5% - The Hindu",
            "link": "https://news.google.com/rss/articles/CBMi123",
            "source_feed": "https://news.google.com/rss",
            "source_name": "Google News",
        },
        {
            "title": "Cabinet approves PM Dhan-Dhaanya Krishi Yojana expansion",
            "link": "https://www.newindianexpress.com/nation/2026/nov/30/cabinet.html",
            "source_name": "Google News",
        },
        {
            "title": "SEBI tightens F&O surveillance norms for retail protection",
            "link": "https://www.moneycontrol.com/news/business/sebi-norms-123.html",
            "source_name": "Discovery",
        },
        {
            "title": "NABARD launches new rural infrastructure refinance window",
            "link": "https://example-aggregator.test/story/12",
            "source_name": "BusinessLine",
        },
    ]
    for art in cases:
        pub = os_mod.trusted_publisher(art)
        assert pub is not None, f"Expected trusted publisher for {art}"
        rec = fv04.recover_origin(art)
        assert rec["source_level"] == 4
        assert rec["source_tier"] == 2
        res = fv04.verify_article(
            {**art, "summary": "Detailed official update covering policy measures and institutional implementation details for aspirants."},
            [],
        )
        assert res["provenance_verified"] is True
        assert res["is_verified"] is True


# ---------------------------------------------------------------------------
# 3. SWAYAM Plus & Breadcrumb Filters + SKIP_REASONS Telemetry
# ---------------------------------------------------------------------------
def test_source_fetch_filters_swayam_ads_and_breadcrumbs_with_skip_reasons(monkeypatch):
    sf = importlib.import_module("pipeline.01_source_fetch")
    assert sf.clean_and_validate_headline("SWAYAM Plus Virtual Internship on Data Analytics Free Online Course")[1] is False
    assert sf.clean_and_validate_headline("Home > Ministry of External Affairs > Press Releases")[1] is False
    assert sf.clean_and_validate_headline("RBI Announces New Digital Lending Norms for Regulated Entities")[1] is True

    now = datetime.now(UTC)
    entries = [
        SimpleNamespace(
            title="SWAYAM Plus Virtual Internship Program Free Online Course",
            link="https://education.gov.in/swayam-plus/internship",
            published_parsed=now.timetuple(),
            summary="Register today",
        ),
        SimpleNamespace(
            title="Home > Ministry of Education > Initiatives",
            link="https://education.gov.in/initiatives",
            published_parsed=now.timetuple(),
            summary="Nav page",
        ),
        SimpleNamespace(
            title="Union Cabinet Approves National Mission on Natural Farming",
            link="https://www.pib.gov.in/PressReleasePage.aspx?PRID=999",
            published_parsed=now.timetuple(),
            summary="Detailed Cabinet release covering natural farming across districts.",
        ),
    ]

    class _Resp:
        status_code = 200
        content = b"<rss/>"
        def raise_for_status(self):
            return None

    monkeypatch.setenv("DRY_RUN", "1")
    monkeypatch.setattr(sf.requests, "get", lambda *a, **kw: _Resp())
    monkeypatch.setattr(sf.feedparser, "parse", lambda _b: SimpleNamespace(bozo=False, entries=entries, status=200))

    spec = sf.SourceSpec(
        source_id="src-41",
        name="Ministry of Education",
        rss_url="https://education.gov.in/rss.xml",
        tier=2,
        official=False,
        category="education",
        language="en",
    )
    arts, total, malformed, err = sf.fetch_spec(spec, now - timedelta(hours=2), now + timedelta(hours=2))
    assert err is None
    assert total == 3
    assert len(arts) == 1
    assert malformed == 2
    assert sf.SKIP_REASONS["src-41"]["swayam_ad"] == 1
    assert sf.SKIP_REASONS["src-41"]["breadcrumb"] == 1


# ---------------------------------------------------------------------------
# 4. Rejection Telemetry in Stage 04 & Stage 07
# ---------------------------------------------------------------------------
def test_stage04_and_stage07_emit_rejection_telemetry(tmp_path, monkeypatch):
    fv04 = importlib.import_module("agents.04_fact_verification")
    sd07 = importlib.import_module("agents.07_student_domain_relevance")
    import pipeline.agent_context as ac
    import pipeline.state as pstate

    monkeypatch.setenv("DRY_RUN", "0")
    monkeypatch.setenv("ALP_DISABLE_LLM_VERIFY", "1")
    monkeypatch.setenv("ALP_SERPER_CORROBORATE", "0")

    raw_path = tmp_path / "raw_daily_2026-12-01.json"
    ver_path = tmp_path / "ver_daily_2026-12-01.json"
    raw_path.write_text(
        json.dumps({
            "articles": [
                {
                    "title": "PIB releases monthly agricultural procurement figures for Rabi season",
                    "link": "https://www.pib.gov.in/PressReleasePage.aspx?PRID=101",
                    "publisher_url": "https://www.pib.gov.in",
                    "official": True,
                    "source_level": 0,
                    "source_tier": 1,
                    "source_name": "PIB",
                    "summary": "Official data issued by Press Information Bureau for wheat and pulses.",
                },
                {
                    "title": "Random unverified blog claims sudden subsidy change without source",
                    "link": "https://unknown-blog.example/post-1",
                    "official": False,
                    "source_level": 5,
                    "source_tier": 3,
                    "source_name": "Unknown Blog",
                    "summary": "Short unverified post.",
                },
            ]
        }),
        encoding="utf-8",
    )

    class _FakeCtx:
        job_date = "2026-12-01"
        def find_input(self, _stage):
            return raw_path
        def output_path(self, _stage):
            return ver_path

    monkeypatch.setattr(ac, "get_context", lambda: _FakeCtx())
    assert fv04.main() == 0
    ver_doc = json.loads(ver_path.read_text(encoding="utf-8"))
    assert len(ver_doc["items"]) == 1
    assert ver_doc["rejection_telemetry"]["rejected"] == 1
    assert ver_doc["rejection_telemetry"]["reasons"]["missing_provenance"] == 1

    # Stage 07 telemetry
    sco_dir = tmp_path / "scored"
    sco_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(pstate, "SCORED_DIR", sco_dir)
    monkeypatch.setenv("ALP_TARGET_NEWS_COUNT", "1")
    (sco_dir / "daily_2026-12-01.json").write_text(
        json.dumps({
            "items": [
                {"event_id": "e1", "headline_en": "Cabinet approves PM Krishi Sinchayee expansion", "category": "Agriculture", "importance_score": 80},
                {"event_id": "e2", "headline_en": "Opposition leader slams rival MP in state rally", "category": "National", "importance_score": 10},
            ]
        }),
        encoding="utf-8",
    )
    ctx07 = {"job_date": "2026-12-01"}
    ag07 = sd07.Agent("daily_2026-12-01", "daily", ctx07)
    ag07.run()
    sco_out = json.loads((sco_dir / "daily_2026-12-01.json").read_text(encoding="utf-8"))
    assert "rejection_telemetry" in sco_out
    assert sco_out["rejection_telemetry"]["dropped"] >= 1


# ---------------------------------------------------------------------------
# 5. AI Router BAD_REQUEST Model Rotation
# ---------------------------------------------------------------------------
def test_ai_router_bad_request_rotates_model_when_alternatives_exist():
    from pipeline import ai_router as ar

    ar.reset_providers()
    prov = ar.Provider(
        name="openrouter_test",
        url="https://example.invalid/v1",
        key="sk-test",
        model="model-bad-400",
        models=["model-bad-400", "model-good"],
    )
    rotated = ar.report_failure("openrouter_test", ar.FailureType.BAD_REQUEST, provider=prov)
    assert rotated is True
    assert prov.model == "model-good"

    single = ar.Provider(
        name="single_test",
        url="https://example.invalid/v1",
        key="sk-test",
        model="only-model",
        models=["only-model"],
    )
    assert ar.report_failure("single_test", ar.FailureType.BAD_REQUEST, provider=single) is False


# ---------------------------------------------------------------------------
# 6. Hindi Postfix & Period Builder Devanagari Letter Gate
# ---------------------------------------------------------------------------
def test_hindi_postfix_proper_nouns_brands_vice_president_and_ordinals():
    from pipeline import hindi_postfix as hp
    from pipeline import period_builder as pb

    # Bare URL with Devanagari danda must NOT pass has_devanagari
    assert pb.has_devanagari("www.pib.gov.in।") is False
    assert pb.has_devanagari("भारत।") is True

    # Vice-राष्ट्रपति -> उपराष्ट्रपति + proper noun Saturday -> शनिवार + Gujarat -> गुजरात
    fixed = hp.apply_glossary(
        "Vice President addressed the summit in Gujarat on Saturday.",
        "Vice-राष्ट्रपति ने Saturday को Gujarat में शिखर सम्मेलन को संबोधित किया।",
    )
    assert "उपराष्ट्रपति" in fixed
    assert "शनिवार" in fixed
    assert "गुजरात" in fixed

    # Ordinals, FY tokens, and expanded ALLOWED_BRANDS should not fail leftover_words
    assert hp.leftover_words("15th वित्त आयोग ने FY26 और Q3 के लिए Swiggy व UPI पर रिपोर्ट दी।") == []
