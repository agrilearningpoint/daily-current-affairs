"""Regression tests for Stage 12 wall-clock deadlines, reserve bounds, and retry reuse."""
from __future__ import annotations

import importlib.util
import json
import time
from pathlib import Path

import pytest
import requests

from pipeline import ai_router, ai_translator, content as content_mod
from pipeline.ai_router import FailureType as FT


def _load_module(rel_path: str, name: str):
    root = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location(name, root / rel_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_source_story(eid: str, title_suffix: str, *, verified: bool = True) -> dict:
    return {
        "event_id": eid,
        "category": "National",
        "headline_en": f"Cabinet approves {title_suffix} programme for agricultural resilience",
        "raw_facts": (
            f"The Union Cabinet approved the {title_suffix} initiative with Rs 2500 crore "
            "outlay for farmers across 14 states on 17 December 2026."
        ),
        "source_name": "PIB",
        "source_url": f"https://pib.gov.in/{eid}",
        "pub_time_ist": "2026-12-17T05:30:00+05:30",
        "is_verified": verified,
        "provenance_verified": verified,
        "verification_mode": "live" if verified else "unverified",
        "importance_score": 85.0,
    }


def _hindi_for(text: str) -> str:
    return f"यह समाचार {text[:35]} किसानों और कृषि विकास के लिए महत्वपूर्ण है (2500 करोड़ रुपये, 14 राज्य)।"


def test_slow_streaming_provider_is_cancelled_at_wall_deadline(monkeypatch):
    """Trickle streaming chunks that keep socket active must still abort at wall deadline."""
    closed = []

    class SlowStreamingResp:
        status_code = 200
        headers = {}
        encoding = "utf-8"
        _content = False

        def iter_content(self, chunk_size=16384):
            for _ in range(40):
                time.sleep(0.08)
                yield b'{"choices":[{"message":{"content":"partial"}}]}'

        def close(self):
            closed.append(True)

    monkeypatch.setattr(requests, "post", lambda *a, **k: SlowStreamingResp())
    monkeypatch.setattr(ai_router, "request_timeout", lambda *_a, **_k: 0.25)

    p = ai_router.Provider(name="openrouter", url="https://openrouter.ai/api/v1/chat/completions",
                           key="k", model="openrouter/free")
    t0 = time.monotonic()
    res, ft = ai_router._call_provider(p, "hello", "general")
    elapsed = time.monotonic() - t0

    assert res is None
    assert ft == FT.TIMEOUT
    assert elapsed < 0.8
    assert closed, "cancelled streaming response must be closed"

    # Same guarantee in ai_translator._call_provider
    closed.clear()
    monkeypatch.setattr(ai_router, "request_timeout", lambda *_a, **_k: 0.25)
    t1 = time.monotonic()
    with pytest.raises(ai_translator.ProviderRequestFailed) as exc_info:
        ai_translator._call_provider(
            {"name": "openrouter", "url": "https://openrouter.ai/api/v1/chat/completions",
             "key": "k", "model": "openrouter/free"},
            "sys",
            "usr",
        )
    assert exc_info.value.timeout is True
    assert (time.monotonic() - t1) < 0.8
    assert closed


def test_socket_read_timeout_vs_total_wall_clock_timeout(monkeypatch):
    """A provider that stalls before headers or across read calls obeys total wall-clock cap."""
    monkeypatch.setenv("ALP_STAGE_TIMEOUT", "900")
    monkeypatch.setenv("ALP_STAGE_STARTED_AT", str(time.time()))

    def slow_connect_post(*a, **k):
        # Simulate requests.post ignoring large socket read timeout (e.g. 60s)
        time.sleep(2.5)
        raise AssertionError("should have timed out before returning")

    monkeypatch.setattr(requests, "post", slow_connect_post)
    t0 = time.monotonic()
    with pytest.raises(requests.Timeout):
        ai_router.post_with_wall_deadline(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={"Authorization": "Bearer k"},
            json_payload={"model": "openrouter/free"},
            wall_timeout=0.3,
        )
    elapsed = time.monotonic() - t0
    assert elapsed < 0.9
    assert ai_router.request_timeout("openrouter") <= 30.0


def test_retired_allam_and_code_models_never_selected():
    groq = ai_router.Provider(
        name="groq", url="https://api.groq.com/openai/v1/chat/completions",
        key="k", model="openai/gpt-oss-120b",
    )
    assert ai_router._choose_live_model(groq, ["allam-2-7b", "qwen/qwen-2.5-coder-32b", "codestral-latest"]) is None
    assert (
        ai_router._choose_live_model(
            groq, ["allam-2-7b", "devstral-small-2505", "llama-3.3-70b-versatile"]
        )
        == "llama-3.3-70b-versatile"
    )


def test_reserve_translation_stops_at_deadline_and_keeps_primary_stories(monkeypatch, tmp_path):
    """Reserves must stop at ALP_RESERVE_TIME_BUDGET without exhausting stage or dropping primaries."""
    mod = _load_module("agents/12_content_editor.py", "ce_reserve_deadline")
    import pipeline.agent_context as agent_context
    import pipeline.artifacts as artifacts
    import pipeline.state as state

    primaries = [_make_source_story(f"p{i}", f"Primary Story {i}") for i in range(18)]
    reserves = [_make_source_story(f"r{i}", f"Reserve Story {i}") for i in range(12)]
    selected_path = tmp_path / "selected.json"
    selected_path.write_text(json.dumps({"items": primaries, "reserves": reserves}), encoding="utf-8")
    out_path = tmp_path / "content" / "daily_2026-12-17.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    written = {}

    class Ctx:
        job_id, job_type, job_date = "daily_2026-12-17", "daily", "2026-12-17"

        def find_input(self, kind):
            return str(selected_path)

        def output_path(self, kind):
            return out_path

    monkeypatch.setattr(agent_context, "get_context", lambda: Ctx())
    monkeypatch.setattr(artifacts, "read_news_items", lambda _p: primaries)
    monkeypatch.setattr(state, "write_json_atomic", lambda path, data: written.update(data=data))
    monkeypatch.setattr(content_mod, "_prefill_headline_translation_cache", lambda *_a, **_k: 0)
    monkeypatch.setattr(content_mod, "_prefill_body_translation_cache", lambda *_a, **_k: 0)
    monkeypatch.setattr(content_mod, "polish_with_ai", lambda text, *_a, **_k: text)
    monkeypatch.setattr(content_mod, "clean_hindi_editorial", lambda text: text)
    monkeypatch.setattr(content_mod, "refresh_content_summaries", lambda _c: None)
    monkeypatch.setattr(content_mod, "_TRANSLATION_CACHE", {})

    built_ids = []

    def fake_translate(text, task="general"):
        if "Reserve Story" in text:
            time.sleep(0.15)
        return _hindi_for(text), "ai_translator", 0.99

    orig_build_entry = content_mod._build_entry

    def tracked_build_entry(it, stats):
        built_ids.append(it["event_id"])
        return orig_build_entry(it, stats)

    monkeypatch.setattr(content_mod, "translate_with_ai_or_fallback", fake_translate)
    monkeypatch.setattr(content_mod, "_build_entry", tracked_build_entry)

    monkeypatch.setenv("DRY_RUN", "0")
    monkeypatch.setenv("ALP_ALLOW_FALLBACK_TRANSLATION", "0")
    monkeypatch.setenv("ALP_CONTENT_SPARES", "10")
    monkeypatch.setenv("ALP_RESERVE_MAX_ITEMS", "6")
    monkeypatch.setenv("ALP_RESERVE_TIME_BUDGET", "0.25")
    monkeypatch.setenv("ALP_STAGE_TIMEOUT", "900")
    monkeypatch.setenv("ALP_STAGE_STARTED_AT", str(time.time()))

    rc = mod.main()
    assert rc == 0
    data = written["data"]
    assert len(data["items"]) == 18
    assert [it["event_id"] for it in data["items"]] == [f"p{i}" for i in range(18)]
    # Reserve loop must stop early instead of building all 12 reserves
    reserve_built = [eid for eid in built_ids if eid.startswith("r")]
    assert len(reserve_built) < len(reserves)


def test_retry_reuses_completed_translations_without_repeating(monkeypatch, tmp_path):
    """Both Stage 12 partial checkpoints and ai_translator job cache skip completed translations on retry."""
    mod = _load_module("agents/12_content_editor.py", "ce_retry_reuse")
    import pipeline.agent_context as agent_context
    import pipeline.artifacts as artifacts
    import pipeline.state as state

    # 1. ai_translator disk cache test
    tx_cache_file = tmp_path / "tx_cache.json"
    monkeypatch.setenv("ALP_TX_CACHE_FILE", str(tx_cache_file))
    monkeypatch.setenv("ALP_DISABLE_TX_DISK_CACHE", "0")
    ai_translator.clear_cache()
    monkeypatch.setattr(
        ai_translator,
        "_PROVIDERS_CACHE",
        [{"name": "groq", "url": "https://g/chat/completions", "key": "k", "model": "m"}],
    )
    provider_calls = []

    def fake_call(provider, system, user):
        provider_calls.append(user)
        return "कैबिनेट ने कृषि विकास के लिए 2500 करोड़ रुपये की योजना को मंजूरी दी।"

    monkeypatch.setattr(ai_translator, "_call_provider", fake_call)
    r1 = ai_translator.translate_content("Cabinet approves Rs 2500 crore agricultural scheme.", task="headline")
    assert r1["passed"] is True and len(provider_calls) == 1

    # Simulate fresh retry process by clearing in-memory LRU only
    ai_translator._CACHE.clear()
    r2 = ai_translator.translate_content("Cabinet approves Rs 2500 crore agricultural scheme.", task="headline")
    assert r2["passed"] is True and r2["translated_hi"] == r1["translated_hi"]
    assert len(provider_calls) == 1, "disk cache must avoid repeating provider call after retry"

    # 2. Stage 12 partial checkpoint test: 3 primary stories already cached in .partial.json
    monkeypatch.delenv("ALP_TX_CACHE_FILE", raising=False)
    primaries = [_make_source_story(f"p{i}", f"Primary Story {i}") for i in range(4)]
    selected_path = tmp_path / "selected.json"
    selected_path.write_text(json.dumps({"items": primaries, "reserves": []}), encoding="utf-8")
    out_path = tmp_path / "content" / "daily_2026-12-17.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    written = {}

    class Ctx:
        job_id, job_type, job_date = "daily_2026-12-17", "daily", "2026-12-17"

        def find_input(self, kind):
            return str(selected_path)

        def output_path(self, kind):
            return out_path

    monkeypatch.setattr(agent_context, "get_context", lambda: Ctx())
    monkeypatch.setattr(artifacts, "read_news_items", lambda _p: primaries)
    monkeypatch.setattr(state, "write_json_atomic", lambda path, data: written.update(data=data))
    monkeypatch.setattr(content_mod, "_prefill_headline_translation_cache", lambda *_a, **_k: 0)
    monkeypatch.setattr(content_mod, "_prefill_body_translation_cache", lambda *_a, **_k: 0)
    monkeypatch.setattr(content_mod, "polish_with_ai", lambda text, *_a, **_k: text)
    monkeypatch.setattr(content_mod, "clean_hindi_editorial", lambda text: text)
    monkeypatch.setattr(content_mod, "refresh_content_summaries", lambda _c: None)
    monkeypatch.setattr(content_mod, "_TRANSLATION_CACHE", {})
    monkeypatch.setattr(content_mod, "translate_with_ai_or_fallback",
                        lambda text, task="general": (_hindi_for(text), "ai_translator", 0.99))

    # Pre-seed partial checkpoint with p0..p2 as if Attempt 1 timed out after completing 3/4
    partial_path = out_path.parent / ".daily_2026-12-17.partial.json"
    cached_entries = {}
    for s in primaries[:3]:
        e = content_mod._build_entry(s, {"ai_passed": 0, "deterministic_fallback": 0, "untranslated": 0})
        cached_entries[s["event_id"]] = e
    partial_path.write_text(json.dumps({"job_id": "daily_2026-12-17", "entries": cached_entries}), encoding="utf-8")

    rebuilt_ids = []
    orig_build_entry = content_mod._build_entry

    def spy_build_entry(it, stats):
        rebuilt_ids.append(it["event_id"])
        return orig_build_entry(it, stats)

    monkeypatch.setattr(content_mod, "_build_entry", spy_build_entry)
    monkeypatch.setenv("DRY_RUN", "0")
    monkeypatch.setenv("ALP_ALLOW_FALLBACK_TRANSLATION", "0")

    rc = mod.main()
    assert rc == 0
    assert rebuilt_ids == ["p3"], f"only uncached p3 should rebuild, got {rebuilt_ids}"
    assert [it["event_id"] for it in written["data"]["items"]] == ["p0", "p1", "p2", "p3"]


def test_all_18_primaries_intact_and_mcq_generation_receives_completed_content(monkeypatch, tmp_path):
    """All 18 completed primary stories survive Stage 12 into Stage 16 MCQ generation intact."""
    mod12 = _load_module("agents/12_content_editor.py", "ce_stage16_handoff")
    mod16 = _load_module("agents/16_mcq_generator.py", "mcq_stage16_handoff")
    import pipeline.agent_context as agent_context
    import pipeline.artifacts as artifacts
    import pipeline.mcq_examiner as mcq_examiner
    import pipeline.mcq_history as mcq_history
    import pipeline.mcq_schema as mcq_schema
    import pipeline.state as state

    primaries = [_make_source_story(f"p{i}", f"Primary Initiative {i}") for i in range(18)]
    reserves = [_make_source_story(f"r{i}", f"Reserve Initiative {i}") for i in range(5)]
    selected_path = tmp_path / "selected.json"
    selected_path.write_text(json.dumps({"items": primaries, "reserves": reserves}), encoding="utf-8")
    content_dir = tmp_path / "content"
    mcq_dir = tmp_path / "mcqs"
    content_dir.mkdir(parents=True, exist_ok=True)
    mcq_dir.mkdir(parents=True, exist_ok=True)
    content_path = content_dir / "daily_2026-12-17.json"

    class Ctx:
        job_id, job_type, job_date = "daily_2026-12-17", "daily", "2026-12-17"

        def find_input(self, kind):
            return str(selected_path)

        def output_path(self, kind):
            return content_path

    def fake_write_atomic(path, data):
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(agent_context, "get_context", lambda: Ctx())
    monkeypatch.setattr(artifacts, "read_news_items", lambda _p: primaries)
    monkeypatch.setattr(state, "CONTENT_DIR", content_dir)
    monkeypatch.setattr(state, "MCQ_DIR", mcq_dir)
    monkeypatch.setattr(state, "write_json_atomic", fake_write_atomic)
    monkeypatch.setattr(state, "data_path", lambda d, jid: Path(d) / f"{jid}.json")
    monkeypatch.setattr(content_mod, "_prefill_headline_translation_cache", lambda *_a, **_k: 0)
    monkeypatch.setattr(content_mod, "_prefill_body_translation_cache", lambda *_a, **_k: 0)
    monkeypatch.setattr(content_mod, "polish_with_ai", lambda text, *_a, **_k: text)
    monkeypatch.setattr(content_mod, "clean_hindi_editorial", lambda text: text)
    monkeypatch.setattr(content_mod, "_TRANSLATION_CACHE", {})
    monkeypatch.setattr(content_mod, "translate_with_ai_or_fallback",
                        lambda text, task="general": (_hindi_for(text), "ai_translator", 0.99))

    # Even if reserves fail translation, all 18 completed primary stories must stay intact
    orig_translate = content_mod.translate_with_ai_or_fallback

    def fail_reserves(text, task="general"):
        if "Reserve Initiative" in text:
            return text, "untranslated", 0.0
        return orig_translate(text, task=task)

    monkeypatch.setattr(content_mod, "translate_with_ai_or_fallback", fail_reserves)
    monkeypatch.setenv("DRY_RUN", "0")
    monkeypatch.setenv("ALP_ALLOW_FALLBACK_TRANSLATION", "0")
    monkeypatch.setenv("ALP_RESERVE_TIME_BUDGET", "5")

    assert mod12.main() == 0
    saved_content = json.loads(content_path.read_text(encoding="utf-8"))
    assert len(saved_content["items"]) == 18
    assert [it["event_id"] for it in saved_content["items"]] == [f"p{i}" for i in range(18)]

    # Stage 16 MCQ generator must receive all 18 primary stories and produce 18 validated MCQs
    received_for_mcq = []

    def fake_llm_mcqs(batch, _ev_fn, extra_check=None):
        received_for_mcq.extend([it["event_id"] for it in batch])
        return {
            it["event_id"]: {
                "event_id": it["event_id"],
                "question_en": f"Which initiative was approved for {it['event_id']}?",
                "question_hi": f"{it['event_id']} के लिए कौन सी पहल स्वीकृत की गई?",
                "options_en": ["A", "B", "C", "D"],
                "options_hi": ["अ", "ब", "स", "द"],
                "correct_index": 0,
                "explanation_en": "Approved by Cabinet.",
                "explanation_hi": "कैबिनेट द्वारा स्वीकृत।",
            }
            for it in batch
        }

    monkeypatch.setattr(mcq_schema, "llm_mode_enabled", lambda: True)
    monkeypatch.setattr(mcq_schema, "generate_llm_mcqs", fake_llm_mcqs)
    monkeypatch.setattr(content_mod, "validate_mcqs", lambda ms, its: (list(ms), []))
    monkeypatch.setattr(mcq_examiner, "examine_mcq", lambda m, it, blind_verify=False: {"passed": True})
    monkeypatch.setattr(mcq_history, "load", lambda: {})
    monkeypatch.setattr(mcq_history, "save", lambda _h: True)
    monkeypatch.setattr(mcq_history, "record", lambda *_a, **_k: 0)
    monkeypatch.setattr(mcq_history, "stats", lambda *_a, **_k: {})

    agent16 = mod16.Agent("daily_2026-12-17", "daily", {})
    ctx16 = agent16.run()
    assert ctx16["validation_status"] == "PASSED"
    assert ctx16["stories_final"] == 18
    assert ctx16["mcqs_generated"] == 18
    assert received_for_mcq == [f"p{i}" for i in range(18)]
    final_content = json.loads(content_path.read_text(encoding="utf-8"))
    final_mcqs = json.loads((mcq_dir / "daily_2026-12-17.json").read_text(encoding="utf-8"))
    assert len(final_content["items"]) == 18
    assert [it["event_id"] for it in final_content["items"]] == [f"p{i}" for i in range(18)]
    mcq_list = final_mcqs.get("mcqs") if isinstance(final_mcqs, dict) else final_mcqs
    assert len(mcq_list) == 18
