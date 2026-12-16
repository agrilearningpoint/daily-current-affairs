"""Regression tests for Defect 3 — keyed HMAC-SHA256 release approval authenticity."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import main
from pipeline import persistence, release_signing, supervisor
from scripts import deliver_edition as de


IST = ZoneInfo("Asia/Kolkata")


import sys


def _load_agent(path_str: str, mod_name: str):
    spec = importlib.util.spec_from_file_location(mod_name, path_str)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_signed_bundle(root: Path, job_id: str, secret: str) -> tuple[Path, Path, dict]:
    (root / "output").mkdir(parents=True, exist_ok=True)
    (root / "logs" / "qa").mkdir(parents=True, exist_ok=True)
    (root / "state" / "locks").mkdir(parents=True, exist_ok=True)
    pdf_path = root / "output" / f"{job_id}.pdf"
    pdf_bytes = b"%PDF-1.4\n%VerifiedEdition\n"
    pdf_path.write_bytes(pdf_bytes)
    pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()

    qa_doc = {
        "job_id": job_id,
        "passed": True,
        "file_sha256": pdf_sha,
        "page_count": 18,
    }
    qa_sha = release_signing.canonical_qa_report_sha256(qa_doc)
    sig = release_signing.sign_release_approval(
        job_id,
        pdf_sha,
        qa_sha,
        True,
        True,
        env={release_signing.SIGNING_SECRET_ENV: secret},
    )
    qa_doc["qa_report_sha256"] = qa_sha
    qa_doc["release_approval"] = {
        "approved": True,
        "visual_passed": True,
        "qa_report_sha256": qa_sha,
        "signature": sig,
        "algorithm": "hmac-sha256",
    }
    qa_path = root / "logs" / "qa" / f"{job_id}_qa.json"
    qa_path.write_text(json.dumps(qa_doc), encoding="utf-8")
    return pdf_path, qa_path, qa_doc


def test_hmac_valid_and_unkeyed_sha256_forgery_rejected(tmp_path, monkeypatch):
    secret = "test-hmac-secret-authentic-99"
    monkeypatch.setenv("ALP_RELEASE_SIGNING_SECRET", secret)
    job_id = "daily_2026-10-16"
    pdf_path, qa_path, qa_doc = _make_signed_bundle(tmp_path, job_id, secret)

    ok, why = release_signing.verify_qa_release_bundle(qa_doc, pdf_path=pdf_path)
    assert ok is True, why

    # Forgery attempt 1: legacy unkeyed SHA-256 signature
    pdf_sha = qa_doc["file_sha256"]
    qa_sha = qa_doc["qa_report_sha256"]
    forged_v1 = hashlib.sha256(f"alp-release-v1|{job_id}|{pdf_sha}|True|True".encode("utf-8")).hexdigest()
    forged_doc = json.loads(json.dumps(qa_doc))
    forged_doc["release_approval"]["signature"] = forged_v1
    ok_f1, why_f1 = release_signing.verify_qa_release_bundle(forged_doc, pdf_path=pdf_path)
    assert ok_f1 is False
    assert "failed" in why_f1.lower() or "mismatch" in why_f1.lower()

    # Forgery attempt 2: unkeyed SHA-256 matching canonical v2 payload without secret
    forged_v2 = hashlib.sha256(
        f"alp-release-hmac-v2|{job_id}|{pdf_sha}|{qa_sha}|True|True".encode("utf-8")
    ).hexdigest()
    forged_doc["release_approval"]["signature"] = forged_v2
    ok_f2, why_f2 = release_signing.verify_qa_release_bundle(forged_doc, pdf_path=pdf_path)
    assert ok_f2 is False
    assert "failed" in why_f2.lower() or "mismatch" in why_f2.lower()


def test_missing_signing_secret_fails_closed(tmp_path, monkeypatch):
    secret = "temporary-signing-secret"
    monkeypatch.setenv("ALP_RELEASE_SIGNING_SECRET", secret)
    job_id = "daily_2026-10-16"
    pdf_path, qa_path, qa_doc = _make_signed_bundle(tmp_path, job_id, secret)

    # Clear secret -> verification, signing, Stage 19, Supervisor, Stage 22 all fail closed
    monkeypatch.delenv("ALP_RELEASE_SIGNING_SECRET", raising=False)
    monkeypatch.delenv("DRY_RUN", raising=False)

    with pytest.raises(release_signing.MissingReleaseSigningSecret):
        release_signing.sign_release_approval(job_id, qa_doc["file_sha256"], qa_doc["qa_report_sha256"], True, True)

    ok, why = release_signing.verify_qa_release_bundle(qa_doc, pdf_path=pdf_path)
    assert ok is False
    assert "ALP_RELEASE_SIGNING_SECRET" in why

    # Stage 19 verify_release_signature fails closed without secret
    qa19 = _load_agent("agents/19_pdf_qa.py", "qa19_missing_secret")
    assert qa19.verify_release_signature(qa_doc) is False

    # Supervisor fails closed without secret
    dec = supervisor.MasterSupervisor(tmp_path, job_id, "daily", "2026-10-16").issue_release_decision(strict_files=True)
    assert dec["approved"] is False

    # Stage 22 publish_pdf fails closed without secret
    pub22 = _load_agent("agents/22_telegram_publisher.py", "pub22_missing_secret")
    monkeypatch.setattr(pub22, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(pub22, "DRY_RUN", False)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "dummy:token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "@dummy")
    assert pub22.publish_pdf(pdf_path, {"version": 1, "records": {}}) is False


def test_pdf_rebuild_and_qa_rebuild_invalidate_prior_approval(tmp_path, monkeypatch):
    secret = "test-rebuild-invalidation-secret"
    monkeypatch.setenv("ALP_RELEASE_SIGNING_SECRET", secret)
    job_id = "daily_2026-10-16"
    pdf_path, qa_path, qa_doc = _make_signed_bundle(tmp_path, job_id, secret)

    # 1. Rebuilding the PDF changes its SHA-256 and invalidates prior release approval
    pdf_path.write_bytes(b"%PDF-1.4\n%RebuiltPDFChangedBytes\n")
    ok_pdf, why_pdf = release_signing.verify_qa_release_bundle(qa_doc, pdf_path=pdf_path)
    assert ok_pdf is False
    assert "PDF" in why_pdf or "sha256" in why_pdf.lower()

    # Restore PDF bytes, then tamper/rebuild QA report metrics without re-signing
    pdf_path.write_bytes(b"%PDF-1.4\n%VerifiedEdition\n")
    rebuilt_qa = json.loads(json.dumps(qa_doc))
    rebuilt_qa["page_count"] = 19
    ok_qa, why_qa = release_signing.verify_qa_release_bundle(rebuilt_qa, pdf_path=pdf_path)
    assert ok_qa is False
    assert "qa_report_sha256" in why_qa or "QA report" in why_qa


def test_deliver_edition_rejects_forged_signature(tmp_path, monkeypatch):
    secret = "test-deliver-forged-secret"
    monkeypatch.setenv("ALP_RELEASE_SIGNING_SECRET", secret)
    job_id = "daily_2026-10-16"
    pdf_path, qa_path, qa_doc = _make_signed_bundle(tmp_path, job_id, secret)
    # Replace valid HMAC with forged unkeyed SHA-256
    qa_doc["release_approval"]["signature"] = hashlib.sha256(b"forged").hexdigest()
    qa_path.write_text(json.dumps(qa_doc), encoding="utf-8")

    jobs_file = tmp_path / "state" / "jobs.json"
    jobs_file.write_text(json.dumps({
        job_id: {
            "job_id": job_id,
            "job_type": "daily",
            "job_date": "2026-10-16",
            "status": "awaiting_publish",
            "lifecycle_state": "READY_FOR_DELIVERY",
            "dry_run": False,
            "artifacts": {f"output/{job_id}.pdf": {"stage": "19_pdf_qa", "sha256": qa_doc["file_sha256"]}},
        }
    }), encoding="utf-8")
    monkeypatch.setattr(main, "JOBS_STATE_PATH", jobs_file)
    monkeypatch.setattr(de, "JOBS_STATE_PATH", jobs_file)
    monkeypatch.delenv("DRY_RUN", raising=False)
    monkeypatch.setenv("ALP_HOLD_PUBLISH", "0")
    monkeypatch.setenv("ALP_PUBLISH_NOT_BEFORE", "06:00")
    monkeypatch.setenv("ALP_PUBLISH_NOT_AFTER", "07:00")

    called = []
    monkeypatch.setattr(de, "run_stage", lambda n, *a, **k: called.append(n) or (True, "ok"))

    rc = de.deliver_edition("2026-10-16", now=datetime(2026, 10, 16, 6, 15, tzinfo=IST))
    assert rc == 1
    assert called == []


def test_secret_redaction_never_exposes_signing_secret(monkeypatch):
    monkeypatch.setenv("ALP_RELEASE_SIGNING_SECRET", "super-secret-value-123")
    raw = "Error with ALP_RELEASE_SIGNING_SECRET=super-secret-value-123 and signature ok"
    redacted = persistence.redact(raw, os.environ)
    assert "super-secret-value-123" not in redacted
    assert "[REDACTED]" in redacted
