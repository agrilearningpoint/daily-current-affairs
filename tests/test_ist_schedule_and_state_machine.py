# -*- coding: utf-8 -*-
"""Simulated-clock & integration tests for IST schedule, state machine,
stale-lock lease recovery, 06:00 IST cutoff, and separated delivery workflow."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

import main
from pipeline import run_state_machine as rsm
from scripts import deliver_edition as de

IST = ZoneInfo("Asia/Kolkata")
ROOT = Path(__file__).resolve().parents[1]


def test_ist_delivery_and_generation_cutoff_simulated_clock():
    ed = "2026-10-15"
    at_0100 = datetime(2026, 10, 15, 1, 0, tzinfo=IST)
    at_0559 = datetime(2026, 10, 15, 5, 59, 59, tzinfo=IST)
    at_0600 = datetime(2026, 10, 15, 6, 0, 0, tzinfo=IST)
    at_065959 = datetime(2026, 10, 15, 6, 59, 59, tzinfo=IST)
    at_0700 = datetime(2026, 10, 15, 7, 0, 0, tzinfo=IST)
    at_0715 = datetime(2026, 10, 15, 7, 15, 0, tzinfo=IST)
    next_day_0630 = datetime(2026, 10, 16, 6, 30, 0, tzinfo=IST)

    # Strict 06:00:00 IST <= now < 07:00:00 IST
    assert rsm.delivery_window_status(ed, now=at_0100) == (False, "before_window")
    assert rsm.delivery_window_status(ed, now=at_0559) == (False, "before_window")
    assert rsm.delivery_window_status(ed, now=at_0600) == (True, "in_window")
    assert rsm.delivery_window_status(ed, now=at_065959) == (True, "in_window")
    assert rsm.delivery_window_status(ed, now=at_0700) == (False, "missed_window")
    assert rsm.delivery_window_status(ed, now=at_0715) == (False, "missed_window")
    assert rsm.delivery_window_status(ed, now=next_day_0630) == (False, "missed_window")

    assert rsm.is_delivery_window_open(ed, now=at_0559) is False
    assert rsm.is_delivery_window_open(ed, now=at_0600) is True
    assert rsm.is_delivery_window_open(ed, now=at_065959) is True
    assert rsm.is_delivery_window_open(ed, now=at_0700) is False
    assert rsm.is_delivery_window_open(ed, now=at_0715) is False
    assert rsm.is_delivery_window_open(ed, now=next_day_0630) is False

    assert rsm.is_generation_cutoff_passed(ed, now=at_0100) is False
    assert rsm.is_generation_cutoff_passed(ed, now=at_0559) is False
    assert rsm.is_generation_cutoff_passed(ed, now=at_0600) is True


def test_lifecycle_state_machine_and_deterministic_ids():
    entry = {}
    for st in (
        "SCHEDULED",
        "FETCHING",
        "PROCESSING",
        "EDITORIAL_QA",
        "MCQ_GENERATION",
        "PDF_RENDERING",
        "PDF_QA",
        "READY_FOR_DELIVERY",
        "DELIVERING",
        "DELIVERED",
    ):
        rsm.record_lifecycle_transition(entry, st, reason=f"step:{st}", run_id="12345", strict=True)
    assert entry["lifecycle_state"] == "DELIVERED"
    assert len(entry["state_history"]) == 10

    with pytest.raises(ValueError, match="Illegal lifecycle transition"):
        rsm.record_lifecycle_transition({"lifecycle_state": "DELIVERED"}, "PDF_RENDERING", strict=True)

    assert rsm.deterministic_run_id("daily_2026-10-15", "2026-10-15", 1) == rsm.deterministic_run_id("daily_2026-10-15", "2026-10-15", 1)
    assert rsm.deterministic_artifact_id("daily_2026-10-15", "abcdef1234567890") == "art-daily_2026-10-15-abcdef123456"


def test_stale_lock_lease_acquisition_rejection_and_reclamation(tmp_path):
    t0 = datetime(2026, 10, 15, 1, 0, tzinfo=IST).astimezone(timezone.utc)
    lease1 = rsm.acquire_run_lease(tmp_path, "daily_2026-10-15", owner_run_id="run-100", ttl_seconds=600, now=t0)
    assert lease1["reclaimed_from"] is None

    # Active lease held by run-100 blocks run-200
    with pytest.raises(BlockingIOError):
        rsm.acquire_run_lease(tmp_path, "daily_2026-10-15", owner_run_id="run-200", ttl_seconds=600, now=t0 + timedelta(seconds=60))

    # Heartbeat extends TTL
    hb = rsm.heartbeat_run_lease(tmp_path, "daily_2026-10-15", owner_run_id="run-100", ttl_seconds=600, now=t0 + timedelta(seconds=300))
    assert hb is not None

    # Once TTL expires, run-200 reclaims cleanly
    lease2 = rsm.acquire_run_lease(tmp_path, "daily_2026-10-15", owner_run_id="run-200", ttl_seconds=600, now=t0 + timedelta(seconds=1000))
    assert lease2["owner_run_id"] == "run-200"
    assert lease2["reclaimed_from"]["owner_run_id"] == "run-100"
    assert lease2["reclaimed_from"]["expired"] is True

    assert rsm.release_run_lease(tmp_path, "daily_2026-10-15", owner_run_id="run-100") is False
    assert rsm.release_run_lease(tmp_path, "daily_2026-10-15", owner_run_id="run-200") is True


def _write_signed_bundle(root: Path, job_id: str, *, passed: bool = True, visual_passed: bool = True):
    from pipeline.release_signing import canonical_qa_report_sha256, sign_release_approval

    (root / "output").mkdir(parents=True, exist_ok=True)
    (root / "logs" / "qa").mkdir(parents=True, exist_ok=True)
    (root / "state" / "locks").mkdir(parents=True, exist_ok=True)
    pdf_path = root / "output" / f"{job_id}.pdf"
    pdf_bytes = b"%PDF-1.4\n%MockVerifiedPDF\n"
    pdf_path.write_bytes(pdf_bytes)
    sha = hashlib.sha256(pdf_bytes).hexdigest()
    qa_doc = {
        "job_id": job_id,
        "passed": passed,
        "file_sha256": sha,
    }
    qa_sha = canonical_qa_report_sha256(qa_doc)
    sig = sign_release_approval(job_id, sha, qa_sha, passed, visual_passed)
    qa_doc["qa_report_sha256"] = qa_sha
    qa_doc["release_approval"] = {
        "approved": passed,
        "visual_passed": visual_passed,
        "qa_report_sha256": qa_sha,
        "signature": sig,
    }
    (root / "logs" / "qa" / f"{job_id}_qa.json").write_text(json.dumps(qa_doc), encoding="utf-8")
    return sha


def test_separated_delivery_gates_and_happy_path(tmp_path, monkeypatch):
    monkeypatch.setenv("ALP_RELEASE_SIGNING_SECRET", "test-delivery-hmac-secret-01")
    job_id = "daily_2026-10-15"
    sha = _write_signed_bundle(tmp_path, job_id, passed=True)
    jobs_file = tmp_path / "state" / "jobs.json"
    jobs_file.write_text(json.dumps({
        job_id: {
            "job_id": job_id,
            "job_type": "daily",
            "job_date": "2026-10-15",
            "status": "awaiting_publish",
            "lifecycle_state": "READY_FOR_DELIVERY",
            "dry_run": False,
            "artifacts": {"output/daily_2026-10-15.pdf": {"stage": "19_pdf_qa", "sha256": sha}},
        }
    }), encoding="utf-8")
    monkeypatch.setattr(main, "JOBS_STATE_PATH", jobs_file)
    monkeypatch.setattr(de, "JOBS_STATE_PATH", jobs_file)
    monkeypatch.delenv("DRY_RUN", raising=False)
    monkeypatch.setenv("ALP_HOLD_PUBLISH", "0")
    monkeypatch.setenv("ALP_PUBLISH_NOT_BEFORE", "06:00")
    monkeypatch.setenv("ALP_PUBLISH_NOT_AFTER", "07:00")

    called_stages = []
    def fake_run_stage(name, script, critical, extra_env):
        called_stages.append(name)
        return True, "ok (attempt 1)"

    monkeypatch.setattr(de, "run_stage", fake_run_stage)
    monkeypatch.setattr(de, "capture", lambda root, jid, st, arts: arts)

    # 1. Before 06:00 IST -> skipped cleanly, zero Telegram calls
    rc_early = de.deliver_edition("2026-10-15", now=datetime(2026, 10, 15, 5, 59, 59, tzinfo=IST))
    assert rc_early == 0
    assert called_stages == []

    # 2. Hold flag active -> blocked fail-closed
    monkeypatch.setenv("ALP_HOLD_PUBLISH", "1")
    rc_hold = de.deliver_edition("2026-10-15", now=datetime(2026, 10, 15, 6, 5, tzinfo=IST))
    assert rc_hold == 1
    assert called_stages == []
    monkeypatch.setenv("ALP_HOLD_PUBLISH", "0")

    # 3. Uncertain ledger -> MANUAL_REVIEW_REQUIRED, blocked
    (tmp_path / "state" / "published_events.json").write_text(
        json.dumps({"version": 1, "records": {"k1": {"job_id": job_id, "chat_id": "@test", "status": "uncertain"}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "@test")
    rc_unc = de.deliver_edition("2026-10-15", now=datetime(2026, 10, 15, 6, 5, tzinfo=IST))
    assert rc_unc == 1
    st_after_unc = json.loads(jobs_file.read_text(encoding="utf-8"))[job_id]
    assert st_after_unc["lifecycle_state"] == "MANUAL_REVIEW_REQUIRED"
    assert st_after_unc.get("recovery_blocked")
    assert called_stages == []

    # 4. DRY_RUN=1 inside window simulates without Telegram send and stays READY_FOR_DELIVERY
    (tmp_path / "state" / "published_events.json").unlink()
    jobs_data = json.loads(jobs_file.read_text(encoding="utf-8"))
    jobs_data[job_id].pop("recovery_blocked", None)
    jobs_data[job_id]["status"] = "awaiting_publish"
    jobs_data[job_id]["lifecycle_state"] = "READY_FOR_DELIVERY"
    jobs_file.write_text(json.dumps(jobs_data), encoding="utf-8")
    monkeypatch.setenv("DRY_RUN", "1")
    rc_dry = de.deliver_edition("2026-10-15", now=datetime(2026, 10, 15, 6, 10, tzinfo=IST))
    assert rc_dry == 0
    assert called_stages == ["22_telegram_publisher", "23_telegram_pin_verifier", "24_final_health_audit"]
    assert json.loads(jobs_file.read_text(encoding="utf-8"))[job_id]["lifecycle_state"] == "READY_FOR_DELIVERY"
    called_stages.clear()
    monkeypatch.delenv("DRY_RUN", raising=False)

    # 5. Live happy path at 06:59:59 IST (upper boundary inclusive-below-07:00)
    rc_ok = de.deliver_edition("2026-10-15", now=datetime(2026, 10, 15, 6, 59, 59, tzinfo=IST))
    assert rc_ok == 0
    assert called_stages == ["22_telegram_publisher", "23_telegram_pin_verifier", "24_final_health_audit"]
    st_final = json.loads(jobs_file.read_text(encoding="utf-8"))[job_id]
    assert st_final["status"] == "success"
    assert st_final["lifecycle_state"] == "DELIVERED"
    assert st_final["pdf_sha256"] == sha


def test_delivery_blocked_at_and_after_0700_ist_and_no_next_day_send(tmp_path, monkeypatch):
    monkeypatch.setenv("ALP_RELEASE_SIGNING_SECRET", "test-delivery-hmac-secret-02")
    job_id = "daily_2026-10-15"
    sha = _write_signed_bundle(tmp_path, job_id, passed=True)
    jobs_file = tmp_path / "state" / "jobs.json"
    jobs_file.write_text(json.dumps({
        job_id: {
            "job_id": job_id,
            "job_type": "daily",
            "job_date": "2026-10-15",
            "status": "awaiting_publish",
            "lifecycle_state": "READY_FOR_DELIVERY",
            "dry_run": False,
            "artifacts": {"output/daily_2026-10-15.pdf": {"stage": "19_pdf_qa", "sha256": sha}},
        }
    }), encoding="utf-8")
    monkeypatch.setattr(main, "JOBS_STATE_PATH", jobs_file)
    monkeypatch.setattr(de, "JOBS_STATE_PATH", jobs_file)
    monkeypatch.setenv("ALP_HOLD_PUBLISH", "0")
    monkeypatch.setenv("ALP_PUBLISH_NOT_BEFORE", "06:00")
    monkeypatch.setenv("ALP_PUBLISH_NOT_AFTER", "07:00")

    called = []
    monkeypatch.setattr(de, "run_stage", lambda n, *a, **k: called.append(n) or (True, "ok"))

    # Exactly 07:00:00 IST -> blocked, records MISSED_DELIVERY_WINDOW
    assert de.deliver_edition("2026-10-15", now=datetime(2026, 10, 15, 7, 0, 0, tzinfo=IST)) == 1
    assert called == []
    st = json.loads(jobs_file.read_text(encoding="utf-8"))[job_id]
    assert st["lifecycle_state"] == "MISSED_DELIVERY_WINDOW"
    assert st["missed_delivery_window"] is True

    # 07:30:00 IST and even DRY_RUN=1 -> still blocked, zero calls
    monkeypatch.setenv("DRY_RUN", "1")
    assert de.deliver_edition("2026-10-15", now=datetime(2026, 10, 15, 7, 30, 0, tzinfo=IST)) == 1
    monkeypatch.delenv("DRY_RUN", raising=False)
    assert called == []

    # Next day at 06:30:00 IST -> old edition 2026-10-15 still blocked (no next-day auto-delivery)
    assert de.deliver_edition("2026-10-15", now=datetime(2026, 10, 16, 6, 30, 0, tzinfo=IST)) == 1
    assert called == []


def test_workflow_ist_schedule_and_separated_delivery_contracts():
    daily_wf = yaml.safe_load((ROOT / ".github" / "workflows" / "daily.yml").read_text(encoding="utf-8"))
    deliver_wf = yaml.safe_load((ROOT / ".github" / "workflows" / "daily-deliver.yml").read_text(encoding="utf-8"))

    # Note PyYAML parses unquoted `on:` as boolean True
    daily_on = daily_wf.get("on", daily_wf.get(True))
    daily_crons = [c["cron"] for c in daily_on["schedule"]]
    assert "47 18 * * *" in daily_crons     # 00:17 IST early wave
    assert "30 19 * * *" in daily_crons     # 01:00 IST
    assert "30 23 * * *" in daily_crons    # 05:00 IST pre-cutoff wave
    assert daily_wf["concurrency"]["cancel-in-progress"] is False

    deliver_on = deliver_wf.get("on", deliver_wf.get(True))
    deliver_crons = [c["cron"] for c in deliver_on["schedule"]]
    assert "17 22 * * *" in deliver_crons    # 03:47 IST pre-congestion wave
    assert "30 0 * * *" in deliver_crons     # 06:00 IST
    assert "20 1 * * *" in deliver_crons     # 06:50 IST
    assert deliver_wf["env"]["ALP_PUBLISH_NOT_BEFORE"] == "06:00"
    assert deliver_wf["env"]["ALP_PUBLISH_NOT_AFTER"] == "14:00"
    assert deliver_wf["concurrency"]["cancel-in-progress"] is False
    # Delivery workflow must remain lightweight (no apt-get HarfBuzz install) and enforce 07:00 cutoff
    deliver_steps_text = json.dumps(deliver_wf["jobs"]["deliver-daily"]["steps"])
    assert "apt-get" not in deliver_steps_text
    assert "deliver_edition.py" in deliver_steps_text
    assert "MISSED_DELIVERY_WINDOW" in deliver_steps_text


def test_watchdog_dispatches_deliver_for_overdue_ready_edition_and_resolves_superseded(tmp_path, monkeypatch):
    from scripts import recover_jobs as rj

    monkeypatch.setattr(main, "ROOT", tmp_path)
    monkeypatch.setattr(main, "JOBS_STATE_PATH", tmp_path / "state" / "jobs.json")
    (tmp_path / "state" / "locks").mkdir(parents=True)
    now = datetime.now(timezone.utc)
    main.save_jobs_state({
        "daily_2026-12-15": {
            "status": "failed",
            "run_attempts": 6,
            "updated_at": now.isoformat(),
        },
        "daily_2026-12-18": {
            "status": "success",
            "lifecycle_state": "DELIVERED",
            "updated_at": (now - timedelta(days=1)).isoformat(),
        },
        "daily_2026-12-19": {
            "status": "awaiting_publish",
            "lifecycle_state": "READY_FOR_DELIVERY",
            "publish_not_before": (now - timedelta(minutes=25)).isoformat(),
            "updated_at": now.isoformat(),
            "run_attempts": 1,
        },
    })
    monkeypatch.setenv("ALP_WATCHDOG_CHECK_MISSING", "0")
    monkeypatch.setenv("ALP_WATCHDOG_PUBLISH_GRACE_MINUTES", "20")
    rc = main.watchdog()
    assert rc == 1
    plan = json.loads((tmp_path / "recovery_plan.json").read_text(encoding="utf-8"))
    assert plan["manual_attention"] == []
    assert any(r["job_id"] == "daily_2026-12-15" and "superseded" in r["reason"] for r in plan["resolved"])
    assert plan["actions"] == [{"job_id": "daily_2026-12-19", "action": "deliver", "reason": "overdue READY_FOR_DELIVERY"}]
    assert rj.recovery_actions(plan) == [("deliver", "daily_2026-12-19")]
    assert rj.recovery_jobs(plan) == ["daily_2026-12-19"]
