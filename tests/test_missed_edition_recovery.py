# -*- coding: utf-8 -*-
"""Tests for owner-authorized missed-edition recovery (scripts/recover_missed_delivery.py)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import yaml

import main
from pipeline.release_signing import canonical_qa_report_sha256, sign_release_approval
from scripts import recover_missed_delivery as rmd

ROOT = Path(__file__).resolve().parents[1]


def _setup_missed_edition(
    tmp_path: Path,
    monkeypatch,
    *,
    lifecycle_state: str = "MISSED_DELIVERY_WINDOW",
    missed_flag: bool = True,
    visual_passed: bool = True,
    qa_passed: bool = True,
    tamper_pdf: bool = False,
    tamper_sig: bool = False,
    with_sup_file: bool = True,
):
    monkeypatch.setenv("ALP_RELEASE_SIGNING_SECRET", "test-missed-recovery-hmac-secret")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-bot-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-1004485392227")
    monkeypatch.delenv("DRY_RUN", raising=False)

    (tmp_path / "output").mkdir(parents=True, exist_ok=True)
    (tmp_path / "logs" / "qa").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "locks").mkdir(parents=True, exist_ok=True)

    job_id = "daily_2026-12-17"
    pdf_path = tmp_path / "output" / f"{job_id}.pdf"
    pdf_bytes = b"%PDF-1.4\n%VerifiedOriginal17Dec\n%%EOF\n"
    pdf_path.write_bytes(pdf_bytes)
    pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()

    qa_doc = {
        "job_id": job_id,
        "passed": qa_passed,
        "file_sha256": pdf_sha,
        "visual_qa": {"passed": visual_passed, "pages_rendered": 73},
    }
    qa_canon = canonical_qa_report_sha256(qa_doc)
    sig = sign_release_approval(job_id, pdf_sha, qa_canon, qa_passed, visual_passed)
    if tamper_sig:
        sig = "0" * 64
    qa_doc["qa_report_sha256"] = qa_canon
    qa_doc["release_approval"] = {
        "approved": qa_passed,
        "visual_passed": visual_passed,
        "qa_report_sha256": qa_canon,
        "signature": sig,
    }
    qa_path = tmp_path / "logs" / "qa" / f"{job_id}_qa.json"
    qa_raw_bytes = json.dumps(qa_doc).encode("utf-8")
    qa_path.write_bytes(qa_raw_bytes)
    qa_raw_sha = hashlib.sha256(qa_raw_bytes).hexdigest()

    if with_sup_file:
        decided_at = "2026-12-17T06:00:00+00:00"
        sup_doc = {
            "job_id": job_id,
            "approved": True,
            "decision": "APPROVED",
            "pdf_sha256": pdf_sha,
            "qa_report_sha256": qa_raw_sha,
            "visual_passed": visual_passed,
            "decided_at": decided_at,
            "approval_token": sign_release_approval(
                job_id, pdf_sha, qa_raw_sha, True, visual_passed, extra=decided_at
            ),
        }
        (tmp_path / "logs" / "qa" / f"{job_id}_release_approval.json").write_text(
            json.dumps(sup_doc), encoding="utf-8"
        )

    if tamper_pdf:
        pdf_path.write_bytes(b"%PDF-1.4\n%Tampered\n%%EOF\n")

    jobs_file = tmp_path / "state" / "jobs.json"
    orig_missed_at = "2026-12-17T07:46:42.376463+00:00"
    jobs_file.write_text(
        json.dumps(
            {
                job_id: {
                    "job_id": job_id,
                    "job_type": "daily",
                    "job_date": "2026-12-17",
                    "status": "failed",
                    "lifecycle_state": lifecycle_state,
                    "missed_delivery_window": missed_flag,
                    "missed_delivery_at": orig_missed_at,
                    "dry_run": False,
                    "checkpoint_run_id": "49992828142",
                    "checkpoint_artifact_id": "17090123066",
                    "pdf_sha256": pdf_sha,
                    "last_success_stage": "19_pdf_qa",
                    "publish_hold": "review",
                    "state_history": [
                        {
                            "from": "READY_FOR_DELIVERY",
                            "to": "MISSED_DELIVERY_WINDOW",
                            "at": orig_missed_at,
                            "run_id": "50003705722",
                            "reason": "missed 06:00-07:00 IST delivery window",
                        }
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(main, "JOBS_STATE_PATH", jobs_file)
    monkeypatch.setattr(rmd, "JOBS_STATE_PATH", jobs_file)
    monkeypatch.setattr(rmd, "capture", lambda _r, _j, _s, arts: arts)
    return job_id, pdf_sha, orig_missed_at, jobs_file


def test_recovery_workflow_contract_and_ordinary_workflows_unchanged():
    wf = yaml.safe_load((ROOT / ".github" / "workflows" / "recover-missed-delivery.yml").read_text(encoding="utf-8"))
    on_block = wf.get("on") or wf.get(True)
    assert list(on_block.keys()) == ["workflow_dispatch"]
    inputs = on_block["workflow_dispatch"]["inputs"]
    assert inputs["date"]["required"] is True
    assert inputs["recovery_reason"]["required"] is True
    assert inputs["owner_authorized"]["required"] is True
    assert inputs["owner_authorized"]["default"] is False
    assert inputs["approving_owner"]["required"] is True
    assert wf["concurrency"]["cancel-in-progress"] is False

    # Normal daily/delivery policy must remain untouched
    deliver_wf = yaml.safe_load((ROOT / ".github" / "workflows" / "daily-deliver.yml").read_text(encoding="utf-8"))
    assert deliver_wf["env"]["ALP_PUBLISH_NOT_BEFORE"] == "06:00"
    assert deliver_wf["env"]["ALP_PUBLISH_NOT_AFTER"] == "07:00"


def test_recovery_refuses_missing_auth_non_missed_state_and_tampered_artifacts(tmp_path, monkeypatch):
    # 1. Refuses without owner_authorized=True
    _, pdf_sha, _, _ = _setup_missed_edition(tmp_path, monkeypatch)
    assert (
        rmd.recover_missed_delivery(
            "2026-12-17",
            recovery_reason="missed_2026-12-17_scheduled_delivery",
            approving_owner="owner",
            owner_authorized=False,
            root=tmp_path,
        )
        == 1
    )

    # 2. Refuses if edition is NOT in MISSED_DELIVERY_WINDOW
    _setup_missed_edition(tmp_path, monkeypatch, lifecycle_state="READY_FOR_DELIVERY", missed_flag=False)
    assert (
        rmd.recover_missed_delivery(
            "2026-12-17",
            recovery_reason="missed_2026-12-17_scheduled_delivery",
            approving_owner="owner",
            owner_authorized=True,
            root=tmp_path,
        )
        == 1
    )

    # 3. Refuses tampered PDF SHA-256
    _setup_missed_edition(tmp_path, monkeypatch, tamper_pdf=True)
    assert (
        rmd.recover_missed_delivery(
            "2026-12-17",
            recovery_reason="missed_2026-12-17_scheduled_delivery",
            approving_owner="owner",
            owner_authorized=True,
            expected_pdf_sha256=pdf_sha,
            root=tmp_path,
        )
        == 1
    )

    # 4. Refuses tampered HMAC signature
    _setup_missed_edition(tmp_path, monkeypatch, tamper_sig=True)
    assert (
        rmd.recover_missed_delivery(
            "2026-12-17",
            recovery_reason="missed_2026-12-17_scheduled_delivery",
            approving_owner="owner",
            owner_authorized=True,
            root=tmp_path,
        )
        == 1
    )

    # 5. Refuses if visual QA failed
    _setup_missed_edition(tmp_path, monkeypatch, visual_passed=False)
    assert (
        rmd.recover_missed_delivery(
            "2026-12-17",
            recovery_reason="missed_2026-12-17_scheduled_delivery",
            approving_owner="owner",
            owner_authorized=True,
            root=tmp_path,
        )
        == 1
    )

    # 6. Refuses if ALP_RELEASE_SIGNING_SECRET is missing
    _setup_missed_edition(tmp_path, monkeypatch)
    monkeypatch.delenv("ALP_RELEASE_SIGNING_SECRET", raising=False)
    assert (
        rmd.recover_missed_delivery(
            "2026-12-17",
            recovery_reason="missed_2026-12-17_scheduled_delivery",
            approving_owner="owner",
            owner_authorized=True,
            root=tmp_path,
        )
        == 1
    )


def test_recovery_refuses_uncertain_ledger_and_prevents_duplicate_send(tmp_path, monkeypatch):
    job_id, pdf_sha, _, jobs_file = _setup_missed_edition(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(rmd, "run_stage", lambda name, *a, **k: calls.append(name) or (True, "ok"))

    # Uncertain ledger -> MANUAL_REVIEW_REQUIRED, zero Telegram calls
    (tmp_path / "state" / "published_events.json").write_text(
        json.dumps({"version": 1, "records": {"k": {"job_id": job_id, "chat_id": "-1004485392227", "status": "uncertain"}}}),
        encoding="utf-8",
    )
    assert (
        rmd.recover_missed_delivery(
            "2026-12-17",
            recovery_reason="missed_2026-12-17_scheduled_delivery",
            approving_owner="owner",
            owner_authorized=True,
            root=tmp_path,
        )
        == 1
    )
    assert calls == []
    assert json.loads(jobs_file.read_text())["daily_2026-12-17"]["lifecycle_state"] == "MANUAL_REVIEW_REQUIRED"

    # Already delivered + pinned -> returns 0 without calling Telegram again
    _setup_missed_edition(tmp_path, monkeypatch)
    (tmp_path / "state" / "published_events.json").write_text(
        json.dumps(
            {
                "version": 1,
                "records": {
                    "k": {
                        "job_id": job_id,
                        "chat_id": "-1004485392227",
                        "status": "success",
                        "dry_run": False,
                        "file_sha256": pdf_sha,
                        "message_id": 901,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "state" / "pin_verification.json").write_text(
        json.dumps(
            {
                "version": 1,
                "records": {
                    "p": {
                        "job_id": job_id,
                        "chat_id": "-1004485392227",
                        "status": "verified",
                        "dry_run": False,
                        "message_id": 901,
                        "pinned_message_id": 901,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assert (
        rmd.recover_missed_delivery(
            "2026-12-17",
            recovery_reason="missed_2026-12-17_scheduled_delivery",
            approving_owner="owner",
            owner_authorized=True,
            root=tmp_path,
        )
        == 0
    )
    assert calls == []


def test_recovery_happy_path_delivers_pins_and_preserves_missed_history(tmp_path, monkeypatch):
    job_id, pdf_sha, orig_missed_at, jobs_file = _setup_missed_edition(tmp_path, monkeypatch)
    observed_in_progress = []

    def fake_run_stage(name, script, critical, extra_env):
        # Verify recovery_in_progress was recorded atomically BEFORE Telegram call
        cur_state = json.loads(jobs_file.read_text(encoding="utf-8"))[job_id]
        observed_in_progress.append((name, cur_state.get("recovery_in_progress"), cur_state.get("lifecycle_state")))
        if name == "22_telegram_publisher":
            (tmp_path / "state" / "published_events.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "records": {
                            "rec-1": {
                                "job_id": job_id,
                                "chat_id": "-1004485392227",
                                "status": "success",
                                "dry_run": False,
                                "file_sha256": pdf_sha,
                                "message_id": 777,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
        elif name == "23_telegram_pin_verifier":
            (tmp_path / "state" / "pin_verification.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "records": {
                            "pin-1": {
                                "job_id": job_id,
                                "chat_id": "-1004485392227",
                                "status": "verified",
                                "dry_run": False,
                                "message_id": 777,
                                "pinned_message_id": 777,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
        return True, "ok"

    monkeypatch.setattr(rmd, "run_stage", fake_run_stage)
    rc = rmd.recover_missed_delivery(
        "2026-12-17",
        recovery_reason="missed_2026-12-17_scheduled_delivery",
        approving_owner="Satya-Owner",
        owner_authorized=True,
        expected_run_id="49992828142",
        expected_pdf_sha256=pdf_sha,
        github_actor="agrilearningpoint",
        root=tmp_path,
    )
    assert rc == 0
    assert observed_in_progress == [
        ("22_telegram_publisher", True, "DELIVERING"),
        ("23_telegram_pin_verifier", True, "DELIVERING"),
        ("24_final_health_audit", True, "DELIVERING"),
    ]

    final_entry = json.loads(jobs_file.read_text(encoding="utf-8"))[job_id]
    assert final_entry["lifecycle_state"] == "DELIVERED"
    assert final_entry["status"] == "success"
    assert final_entry["last_success_stage"] == "24_final_health_audit"
    assert "recovery_in_progress" not in final_entry
    # Original missed-window audit trail is preserved untouched
    assert final_entry["missed_delivery_window"] is True
    assert final_entry["missed_delivery_at"] == orig_missed_at
    assert any(h.get("to") == "MISSED_DELIVERY_WINDOW" for h in final_entry["state_history"])

    rec = final_entry["missed_window_recovery"]
    assert rec["status"] == "completed"
    assert rec["recovery_reason"] == "missed_2026-12-17_scheduled_delivery"
    assert rec["approving_owner"] == "Satya-Owner"
    assert rec["original_run_id"] == "49992828142"
    assert rec["pdf_sha256"] == pdf_sha
    assert rec["hmac_verified"] is True
    assert rec["visual_qa_passed"] is True
    assert rec["telegram_message_id"] == 777
    assert rec["pinned_message_id"] == 777
    assert rec["pin_status"] == "verified"

    pj = json.loads((tmp_path / "state" / "published_jobs.json").read_text(encoding="utf-8"))
    assert pj[job_id]["message_id"] == 777
    assert pj[job_id]["pinned_message_id"] == 777
    assert (tmp_path / "logs" / "qa" / f"{job_id}_recovery_audit.json").is_file()


def test_recovery_guards_and_uncertain_failure_preserve_audit_history(tmp_path, monkeypatch):
    job_id, pdf_sha, orig_missed_at, jobs_file = _setup_missed_edition(tmp_path, monkeypatch)

    # Wrong expected_run_id refuses
    assert (
        rmd.recover_missed_delivery(
            "2026-12-17",
            recovery_reason="missed_2026-12-17_scheduled_delivery",
            approving_owner="owner",
            owner_authorized=True,
            expected_run_id="99999999999",
            root=tmp_path,
        )
        == 1
    )

    # DRY_RUN=1 refuses
    monkeypatch.setenv("DRY_RUN", "1")
    assert (
        rmd.recover_missed_delivery(
            "2026-12-17",
            recovery_reason="missed_2026-12-17_scheduled_delivery",
            approving_owner="owner",
            owner_authorized=True,
            root=tmp_path,
        )
        == 1
    )
    monkeypatch.delenv("DRY_RUN", raising=False)

    # Stage 22 failure with uncertain ledger marks MANUAL_REVIEW_REQUIRED and preserves original missed history
    def fail_uncertain(name, script, critical, extra_env):
        (tmp_path / "state" / "published_events.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "records": {
                        "k": {
                            "job_id": job_id,
                            "chat_id": "-1004485392227",
                            "status": "uncertain",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        return False, "network timeout after sendDocument"

    monkeypatch.setattr(rmd, "run_stage", fail_uncertain)
    rc = rmd.recover_missed_delivery(
        "2026-12-17",
        recovery_reason="missed_2026-12-17_scheduled_delivery",
        approving_owner="Satya-Owner",
        owner_authorized=True,
        expected_run_id="49992828142",
        expected_pdf_sha256=pdf_sha,
        root=tmp_path,
    )
    assert rc == 1
    st = json.loads(jobs_file.read_text(encoding="utf-8"))[job_id]
    assert st["lifecycle_state"] == "MANUAL_REVIEW_REQUIRED"
    assert "recovery_in_progress" not in st
    assert st["missed_delivery_window"] is True
    assert st["missed_delivery_at"] == orig_missed_at
    assert st["missed_window_recovery"]["status"] == "blocked_uncertain"

