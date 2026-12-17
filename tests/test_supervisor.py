"""Tests for MasterSupervisor (Phase 1-2 lifecycle, bounded repair, release approval) and Agent 25."""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

import main
from pipeline.persistence import write_json_atomic
from pipeline.supervisor import (
    MasterSupervisor,
    STAGE_STATUS_FAILED_FINAL,
    STAGE_STATUS_PASS,
    STAGE_STATUS_REPAIR,
    release_approval_path,
    verify_release_approval,
)

ROOT = Path(__file__).resolve().parents[1]


def _load_agent(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_supervisor_detects_missing_output_despite_exit_zero(tmp_path):
    (tmp_path / "config").mkdir(parents=True)
    (tmp_path / "config" / "supervisor_policy.json").write_text(
        (ROOT / "config" / "supervisor_policy.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    sup = MasterSupervisor(tmp_path, "daily_2026-11-28", "daily", "2026-11-28")
    critique = sup.observe_and_critique(
        "04_fact_verification",
        exit_ok=True,
        msg="ok",
        duration_s=1.2,
        strict_files=True,
    )
    assert critique.status == STAGE_STATUS_REPAIR
    assert "missing or empty required output: data/verified/daily_2026-11-28.json" in critique.reasons


def test_supervisor_downstream_invalidation_and_bounded_repair_budget(tmp_path, monkeypatch):
    monkeypatch.setenv("ALP_MAX_REPAIR_CYCLES", "3")
    (tmp_path / "config").mkdir(parents=True)
    (tmp_path / "config" / "supervisor_policy.json").write_text(
        (ROOT / "config" / "supervisor_policy.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    sup = MasterSupervisor(tmp_path, "daily_2026-11-28", "daily", "2026-11-28")
    stages = ["12_content_editor", "16_mcq_generator", "18_pdf_design", "19_pdf_qa"]
    write_json_atomic(tmp_path / "data/content/daily_2026-11-28.json", {"items": [{"id": 1}]})
    sup.plan(stages, None, {})
    sup.state["completed_stages"] = list(stages)
    sup.state["pending_stages"] = []
    sup.save()

    affected = sup.invalidate_downstream(stages, "16_mcq_generator")
    assert affected == ["16_mcq_generator", "18_pdf_design", "19_pdf_qa"]
    assert sup.state["completed_stages"] == ["12_content_editor"]
    assert sup.state["final_release_decision"]["approved"] is False

    defect = "19_pdf_qa:19_pdf_qa reported passed=False"
    for i in range(1, 4):
        assert sup._can_repair(defect) is True
        sup.record_repair_attempt(defect, "18_pdf_design", ["layout defect"])
    assert sup._can_repair(defect) is False
    critique = sup.observe_and_critique(
        "19_pdf_qa",
        exit_ok=False,
        msg="19_pdf_qa reported passed=False",
        duration_s=0.5,
        strict_files=True,
    )
    assert critique.status == STAGE_STATUS_FAILED_FINAL


def test_supervisor_release_approval_token_and_tamper_rejection(tmp_path, monkeypatch):
    monkeypatch.setenv("ALP_RELEASE_SIGNING_SECRET", "test-supervisor-hmac-secret-01")
    (tmp_path / "config").mkdir(parents=True)
    (tmp_path / "config" / "supervisor_policy.json").write_text(
        (ROOT / "config" / "supervisor_policy.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    job = "daily_2026-11-28"
    pdf = tmp_path / "output" / f"{job}.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"%PDF-1.4\nhello world\n%%EOF")
    pdf_sha = hashlib.sha256(pdf.read_bytes()).hexdigest()

    qa = tmp_path / "logs" / "qa" / f"{job}_qa.json"
    qa.parent.mkdir(parents=True)
    write_json_atomic(qa, {"job_id": job, "passed": True, "file_sha256": pdf_sha, "issues": []})
    qa_sha = hashlib.sha256(qa.read_bytes()).hexdigest()

    sup = MasterSupervisor(tmp_path, job, "daily", "2026-11-28")
    decision = sup.issue_release_decision(strict_files=True)
    assert decision["approved"] is True
    assert decision["decision"] == "APPROVED"

    ok, _ = verify_release_approval(tmp_path, job, pdf_sha, qa_sha, require_approval_file=True)
    assert ok is True

    # Tampered PDF hash must fail verification even if QA file exists.
    ok_bad, reason = verify_release_approval(tmp_path, job, "0" * 64, qa_sha, require_approval_file=True)
    assert ok_bad is False
    assert "pdf_sha256" in reason

    # Tampered approval token fails.
    ap = release_approval_path(tmp_path, job)
    rec = json.loads(ap.read_text(encoding="utf-8"))
    rec["approval_token"] = "tampered"
    write_json_atomic(ap, rec)
    ok_tok, reason_tok = verify_release_approval(tmp_path, job, pdf_sha, qa_sha, require_approval_file=True)
    assert ok_tok is False
    assert "token" in reason_tok


def test_main_execute_job_runs_supervisor_repair_rewind(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "ROOT", tmp_path)
    monkeypatch.setattr(main, "JOBS_STATE_PATH", tmp_path / "state/jobs.json")
    (tmp_path / "state/locks").mkdir(parents=True)
    (tmp_path / "config").mkdir(parents=True)
    (tmp_path / "config/supervisor_policy.json").write_text(
        (ROOT / "config/supervisor_policy.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    job = "daily_2026-11-28"
    pdf = tmp_path / f"output/{job}.pdf"
    pdf.parent.mkdir(parents=True)
    qa = tmp_path / f"logs/qa/{job}_qa.json"
    qa.parent.mkdir(parents=True)
    selected = tmp_path / f"data/selected/{job}.json"
    selected.parent.mkdir(parents=True)
    write_json_atomic(selected, {"items": [{"headline_en": "Test", "event_id": "e1"}]})
    content = tmp_path / f"data/content/{job}.json"
    content.parent.mkdir(parents=True)
    write_json_atomic(content, {"items": [{"headline_en": "Test", "event_id": "e1"}]})

    stages = [("18_pdf_design", "x", True), ("19_pdf_qa", "y", True)]
    monkeypatch.setitem(main.STAGES_BY_TYPE, "daily", stages)
    monkeypatch.setattr(main, "validate_settings", lambda jt: None)
    monkeypatch.setenv("DRY_RUN", "1")
    monkeypatch.setenv("ALP_MAX_REPAIR_CYCLES", "2")

    calls = []

    def fake_run(name, script, critical, extra_env):
        calls.append(name)
        if name == "18_pdf_design":
            pdf.write_bytes(b"%PDF-1.4\nrepaired\n%%EOF")
            return True, "ok"
        if name == "19_pdf_qa":
            digest = hashlib.sha256(pdf.read_bytes()).hexdigest()
            passed = calls.count("19_pdf_qa") >= 2
            write_json_atomic(qa, {"job_id": job, "passed": passed, "file_sha256": digest, "issues": []})
            return passed, ("ok" if passed else "layout issue")
        return True, "ok"

    monkeypatch.setattr(main, "run_stage", fake_run)
    code = main.execute_job("daily", "2026-11-28")
    assert code == 0
    assert calls == ["18_pdf_design", "19_pdf_qa", "18_pdf_design", "19_pdf_qa"]

    sup = MasterSupervisor(tmp_path, job, "daily", "2026-11-28")
    assert len(sup.state["repair_history"]) == 1
    assert sup.state["stage_statuses"]["19_pdf_qa"]["status"] == STAGE_STATUS_PASS


def test_agent25_preserves_valid_jobs_and_quarantines_corrupt(tmp_path):
    a25 = _load_agent("agents/25_auto_healer.py", "a25_test")
    sdir = tmp_path / "state"
    (sdir / "locks").mkdir(parents=True)
    jobs_file = sdir / "jobs.json"
    jobs_file.write_text('{"daily_2026-11-27": {"status": "success"}}', encoding="utf-8")

    # Valid jobs.json must NEVER be wiped even if error mentions state_corruption.
    res_valid = a25.execute_rule_based_recovery("daily_x", "state_corruption", "jsondecodeerror", state_dir=sdir)
    assert res_valid["status"] == "recovered"
    assert json.loads(jobs_file.read_text(encoding="utf-8")) == {"daily_2026-11-27": {"status": "success"}}

    # Genuinely corrupt jobs.json is quarantined, leaving empty valid state.
    jobs_file.write_text("{corrupt", encoding="utf-8")
    res_bad = a25.execute_rule_based_recovery("daily_y", "state_corruption", "jsondecodeerror", state_dir=sdir)
    assert res_bad["status"] == "recovered"
    assert json.loads(jobs_file.read_text(encoding="utf-8")) == {}
    assert list(sdir.glob("jobs.corrupt.*.json"))


# --------------------------------------------------------------------------- #
# Release gate severity policy (2026-11-30: six daily runs + the 11-29 weekly
# were killed by *warnings* that stage 19 had already tolerated)
# --------------------------------------------------------------------------- #
def _write_qa_edition(tmp_path, job, issues, passed=True):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    policy = ROOT / "config" / "supervisor_policy.json"
    if policy.is_file():
        (tmp_path / "config" / "supervisor_policy.json").write_text(
            policy.read_text(encoding="utf-8"), encoding="utf-8")
    pdf = tmp_path / "output" / f"{job}.pdf"
    pdf.parent.mkdir(parents=True, exist_ok=True)
    pdf.write_bytes(b"%PDF-1.4\nhello world\n%%EOF")
    pdf_sha = hashlib.sha256(pdf.read_bytes()).hexdigest()
    qa = tmp_path / "logs" / "qa" / f"{job}_qa.json"
    qa.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(qa, {"job_id": job, "passed": passed,
                           "file_sha256": pdf_sha, "issues": issues})
    return pdf_sha


def test_advisory_qa_warning_does_not_block_release(tmp_path, monkeypatch):
    """13/15 slots is inside stage 19's own floor — it must not kill the run."""
    monkeypatch.setenv("ALP_RELEASE_SIGNING_SECRET", "test-supervisor-hmac-secret-02")
    monkeypatch.delenv("PDF_QA_STRICT", raising=False)
    job = "daily_2026-11-30"
    _write_qa_edition(tmp_path, job, [
        {"severity": "warning", "code": "edition_story_shortfall",
         "message": "Edition has 13/15 selected-story slots filled"},
        {"severity": "info", "code": "few_photos", "message": "6 real news photos (target 10)"},
    ])
    decision = MasterSupervisor(tmp_path, job, "daily", "2026-11-30").issue_release_decision(
        strict_files=True)
    assert decision["approved"] is True, decision["reasons"]
    assert decision["advisory_warnings"] == ["edition_story_shortfall"]


def test_p0_qa_error_still_blocks_release(tmp_path, monkeypatch):
    monkeypatch.delenv("PDF_QA_STRICT", raising=False)
    job = "daily_2026-11-30"
    _write_qa_edition(tmp_path, job, [
        {"severity": "error", "code": "explanation_dateline_leakage",
         "message": "PDF contains unstripped news dateline"}])
    decision = MasterSupervisor(tmp_path, job, "daily", "2026-11-30").issue_release_decision(
        strict_files=True)
    assert decision["approved"] is False
    assert any("P0 QA error" in r for r in decision["reasons"])


def test_pdf_qa_strict_opt_in_still_blocks_warnings(tmp_path, monkeypatch):
    """The knob still exists for a deliberately perfect-only release."""
    monkeypatch.setenv("PDF_QA_STRICT", "1")
    job = "daily_2026-11-30"
    _write_qa_edition(tmp_path, job, [
        {"severity": "warning", "code": "near_empty_pages", "message": "1 near-empty page"}])
    decision = MasterSupervisor(tmp_path, job, "daily", "2026-11-30").issue_release_decision(
        strict_files=True)
    assert decision["approved"] is False
    assert any("P1 QA warning in strict mode" in r for r in decision["reasons"])


# --------------------------------------------------------------------------- #
# Repair-loop budget (2026-11-30: run #523 rebuilt the same PDF 36 times until
# GitHub's 45-minute job timeout cancelled it)
# --------------------------------------------------------------------------- #
_VOLATILE_REASON = (
    "failed after 3 attempt(s): /home/runner/work/daily-current-affairs/daily-current-affairs/"
    "output/daily_2026-11-30.pdf\nSize:           1467 KB\nPages:           25\n"
    "Chars:           42952\nDevanagari:      13353 (31.1%)"
)


def _make_sup(tmp_path, job="daily_2026-11-30"):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    policy = ROOT / "config" / "supervisor_policy.json"
    if policy.is_file():
        (tmp_path / "config" / "supervisor_policy.json").write_text(
            policy.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "logs" / "qa").mkdir(parents=True, exist_ok=True)
    write_json_atomic(tmp_path / "logs" / "qa" / f"{job}_qa.json", {
        "job_id": job, "passed": False, "issues": [
            {"severity": "error", "code": "edition_story_shortfall",
             "message": "Edition has 12 stories for 15 selected (floor 13)"}]})
    return MasterSupervisor(tmp_path, job, "daily", "2026-11-30")


def test_long_defect_reason_still_consumes_the_repair_budget(tmp_path, monkeypatch):
    """The probe key and the accounting key must be the same string.

    They used to differ once a reason exceeded 80 chars (`'|'.join(reasons[:1])`
    vs `reasons[0][:80]`), so `used` stayed 0 and the loop never terminated.
    """
    monkeypatch.delenv("ALP_MAX_REPAIR_CYCLES", raising=False)
    monkeypatch.delenv("ALP_MAX_TOTAL_REPAIR_CYCLES", raising=False)
    sup = _make_sup(tmp_path)
    statuses = []
    for _ in range(6):
        critique = sup.observe_and_critique(
            "19_pdf_qa", exit_ok=False, msg=_VOLATILE_REASON, duration_s=12.0, strict_files=False)
        statuses.append(critique.status)
        if critique.status == STAGE_STATUS_REPAIR:
            sup.record_repair_attempt(critique.defect_key, critique.repair_target, critique.reasons)
    assert statuses[:3] == [STAGE_STATUS_REPAIR] * 3, statuses
    assert statuses[3:] == [STAGE_STATUS_FAILED_FINAL] * 3, statuses
    assert sum((sup.state.get("repair_attempts") or {}).values()) == 3


def test_volatile_numbers_in_the_reason_do_not_restart_the_budget(tmp_path, monkeypatch):
    """Same defect, different byte size / page count => same accounting key."""
    monkeypatch.delenv("ALP_MAX_REPAIR_CYCLES", raising=False)
    monkeypatch.delenv("ALP_MAX_TOTAL_REPAIR_CYCLES", raising=False)
    sup = _make_sup(tmp_path)
    cycles = 0
    for size in (1467, 1471, 1468, 1475, 1470, 1469):
        reason = _VOLATILE_REASON.replace("1467 KB", f"{size} KB")
        critique = sup.observe_and_critique(
            "19_pdf_qa", exit_ok=False, msg=reason, duration_s=12.0, strict_files=False)
        if critique.status == STAGE_STATUS_REPAIR:
            cycles += 1
            sup.record_repair_attempt(critique.defect_key, critique.repair_target, critique.reasons)
    assert cycles == 3, f"budget restarted on volatile text: {cycles} cycles"
    assert len(sup.state.get("repair_attempts") or {}) == 1


def test_global_repair_cap_stops_a_run_even_with_shifting_defect_keys(tmp_path, monkeypatch):
    """Backstop: a run can never rebuild the edition forever."""
    monkeypatch.setenv("ALP_MAX_REPAIR_CYCLES", "3")
    monkeypatch.setenv("ALP_MAX_TOTAL_REPAIR_CYCLES", "7")
    sup = _make_sup(tmp_path)
    cycles = 0
    for i in range(30):
        # Distinct defect key every time (what a shifting reason would produce).
        key = f"19_pdf_qa:distinct-defect-{i}"
        if sup._can_repair(key):
            cycles += 1
            sup.record_repair_attempt(key, "18_pdf_design", [f"defect {i}"])
    assert cycles == 7, cycles
    assert sup._can_repair("19_pdf_qa:another-new-defect") is False


def test_story_shortfall_routes_to_the_mcq_stage_not_pdf_design(tmp_path, monkeypatch):
    """Stage 16 drops stories it cannot ground an MCQ in, and owns the reserves.

    Routing this to 18_pdf_design (the old default) re-rendered the identical
    item list every cycle, so the repair could never clear the defect.
    """
    monkeypatch.delenv("ALP_MAX_REPAIR_CYCLES", raising=False)
    monkeypatch.delenv("ALP_MAX_TOTAL_REPAIR_CYCLES", raising=False)
    sup = _make_sup(tmp_path)
    critique = sup.observe_and_critique(
        "19_pdf_qa", exit_ok=False, msg=_VOLATILE_REASON, duration_s=12.0, strict_files=False)
    assert critique.status == STAGE_STATUS_REPAIR
    assert critique.repair_target == "16_mcq_generator"
    assert critique.defect_key == "19_pdf_qa:edition_story_shortfall"


@pytest.mark.parametrize("code,expected", [
    ("mcq_repeat_from_earlier_edition", "16_mcq_generator"),
    ("insufficient_mcqs", "16_mcq_generator"),
    ("phrase_recognition_mcq", "16_mcq_generator"),
    ("title_only_stories", "12_content_editor"),
    ("insufficient_hindi", "12_content_editor"),
    ("broken_hindi_grammar", "17c_static_gk_validator"),
    ("near_empty_pages", "18_pdf_design"),
    ("cannot_open", "18_pdf_design"),
    ("stale_qa_report", "19_pdf_qa"),
])
def test_qa_repair_routing_is_stable_per_code(code, expected):
    from pipeline.supervisor import MasterSupervisor as _MS
    sup = _MS.__new__(_MS)
    assert sup._infer_qa_repair_target({"issues": [{"code": code}]}) == expected


def test_qa_repair_routing_prioritizes_error_over_warning():
    from pipeline.supervisor import MasterSupervisor as _MS
    sup = _MS.__new__(_MS)
    qa = {
        "issues": [
            {"severity": "warning", "code": "edition_story_shortfall"},
            {"severity": "error", "code": "truncated_dangling_sentence"},
        ]
    }
    assert sup._infer_qa_repair_target(qa) == "12_content_editor"


def test_stage16_retry_restores_full_stage12_pool_instead_of_shrinking(tmp_path, monkeypatch):
    import importlib.util
    import sys
    from pipeline import state as pstate

    monkeypatch.setattr(pstate, "ROOT", tmp_path)
    monkeypatch.setattr(pstate, "CONTENT_DIR", tmp_path / "data/content")
    monkeypatch.setattr(pstate, "MCQ_DIR", tmp_path / "data/mcq")
    monkeypatch.setenv("ALP_MCQ_HISTORY_PATH", str(tmp_path / "state/mcq_history.json"))
    monkeypatch.setenv("ALP_MEMORY_PATH", str(tmp_path / "state/importance_memory.json"))
    (tmp_path / "data/content").mkdir(parents=True)
    (tmp_path / "data/mcq").mkdir(parents=True)
    (tmp_path / "state/locks").mkdir(parents=True)

    job_id = "daily_2026-12-02"

    def _story(idx):
        return {
            "event_id": f"ev_{idx}",
            "headline_en": f"Cabinet approves Agriculture Credit Guarantee Fund {idx} for Farmers",
            "headline_hi": f"मंत्रिमंडल ने किसानों के लिए कृषि ऋण गारंटी कोष {idx} को मंजूरी दी",
            "summary_en": f"Summary for event {idx}.",
            "summary_hi": f"घटना {idx} का सारांश।",
            "detailed_explanation_en": f"Ministry of Agriculture launched scheme {idx} with Rs {100 + idx} crore outlay.",
            "detailed_explanation_hi": f"कृषि मंत्रालय ने {100 + idx} करोड़ रुपये के परिव्यय से योजना {idx} शुरू की।",
            "key_points_en": [f"Key point {idx}"],
            "key_points_hi": [f"मुख्य बिंदु {idx}।"],
        }

    pstate.write_json_atomic(
        pstate.data_path(pstate.CONTENT_DIR, job_id),
        {"items": [_story(i) for i in range(1, 16)], "reserve_items": [_story(i) for i in range(16, 20)]},
    )

    spec = importlib.util.spec_from_file_location("a16_retry_mod", str(ROOT / "agents" / "16_mcq_generator.py"))
    a16 = importlib.util.module_from_spec(spec)
    sys.modules["a16_retry_mod"] = a16
    spec.loader.exec_module(a16)

    import pipeline.mcq_schema as ms
    import pipeline.mcq_builder as mb
    import pipeline.content as pc

    monkeypatch.setattr(ms, "llm_mode_enabled", lambda: False)
    # Fail ev_1 on pass 1, succeed on pass 2; ensure pass 2 still sees all 15 primary + 4 reserves
    seen_targets = []
    attempt = {"n": 0}

    def fake_cands(ci, ev, pools, all_items, llm, vctx):
        if attempt["n"] == 1 and ci["event_id"] == "ev_1":
            return []
        idx = int(ci["event_id"].split("_")[1])
        return [{
            "event_id": ci["event_id"],
            "question_en": f"Which ministry launched Agriculture Guarantee Scheme {idx}?",
            "question_hi": f"किस मंत्रालय ने कृषि गारंटी योजना {idx} शुरू की?",
            "options": [f"Agriculture {idx}", f"Finance {idx}", f"Defence {idx}", f"Railways {idx}", f"Power {idx}"],
            "options_hi": [f"कृषि {idx}", f"वित्त {idx}", f"रक्षा {idx}", f"रेलवे {idx}", f"ऊर्जा {idx}"],
            "correct": "A",
            "explanation_en": f"Ministry of Agriculture launched scheme {idx}.",
            "explanation_hi": f"कृषि मंत्रालय ने योजना {idx} शुरू की।",
            "type": "test",
        }]

    monkeypatch.setattr(mb, "candidates_for_item", fake_cands)
    monkeypatch.setattr(mb, "first_valid", lambda cands, ci, seen: ((cands[0], []) if cands else (None, ["declined"])))
    monkeypatch.setattr(pc, "validate_mcqs", lambda mcqs, items: (mcqs, []))

    attempt["n"] = 1
    ctx1 = a16.Agent(job_id, "daily", {}).run()
    seen_targets.append(ctx1["stories_final"])
    # Simulate 17_mcq_validator removing 1 item afterward (now content["items"] has 14 items and 3 reserves)
    saved = pstate.read_json(pstate.data_path(pstate.CONTENT_DIR, job_id))
    saved["items"] = saved["items"][:14]
    pstate.write_json_atomic(pstate.data_path(pstate.CONTENT_DIR, job_id), saved)

    attempt["n"] = 2
    ctx2 = a16.Agent(job_id, "daily", {}).run()
    seen_targets.append(ctx2["stories_final"])
    assert seen_targets == [15, 15], seen_targets
