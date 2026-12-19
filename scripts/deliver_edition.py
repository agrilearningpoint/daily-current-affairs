#!/usr/bin/env python3
"""Separated Lightweight Telegram Delivery Runner (06:00-07:00 IST window).

Delivers an already-generated, QA-verified, SHA-approved daily PDF without
re-running collection, AI editing, MCQ generation, or PDF rendering.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from main import (  # noqa: E402
    JOBS_STATE_PATH,
    job_context_env,
    load_jobs_state,
    log,
    log_err,
    run_stage,
    save_jobs_state,
    update_job,
)
from pipeline.checkpoints import capture  # noqa: E402
from pipeline.persistence import file_lock  # noqa: E402
from pipeline.publication import (  # noqa: E402
    publication_issues,
    records_at,
    resolve_publish_hold,
)
from pipeline.release_signing import (  # noqa: E402
    canonical_qa_report_sha256,
    verify_release_hmac,
)
from pipeline.run_state_machine import (  # noqa: E402
    acquire_run_lease,
    delivery_window_status,
    mark_missed_delivery_window,
    release_run_lease,
)
from pipeline.supervisor import verify_release_approval  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")


def _verify_release_bundle(root: Path, job_id: str) -> tuple[bool, str, str]:
    """Verify PDF + QA + HMAC-SHA256 release approval exist and match by SHA-256.

    Fails closed when:
      - PDF or QA report is missing/unreadable
      - QA failed or PDF SHA-256 changed (rebuild invalidates prior approval)
      - QA report body changed (qa_report_sha256 mismatch invalidates prior approval)
      - ALP_RELEASE_SIGNING_SECRET is missing
      - HMAC-SHA256 signature is missing, unkeyed, or tampered
      - Supervisor {job_id}_release_approval.json fails verification when present
    """
    pdf_path = root / "output" / f"{job_id}.pdf"
    qa_path = root / "logs" / "qa" / f"{job_id}_qa.json"
    rel_sup_path = root / "logs" / "qa" / f"{job_id}_release_approval.json"
    rel_qa_path = root / "logs" / "qa" / f"{job_id}_release.json"
    if not pdf_path.is_file():
        return False, "", f"missing PDF at {pdf_path}"
    if not qa_path.is_file():
        return False, "", f"missing QA report at {qa_path}"
    try:
        pdf_sha = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
        qa_bytes = qa_path.read_bytes()
        qa_raw_sha = hashlib.sha256(qa_bytes).hexdigest()
        qa = json.loads(qa_bytes.decode("utf-8"))
    except (OSError, ValueError) as exc:
        return False, "", f"unreadable PDF/QA: {exc}"

    if qa.get("passed") is not True or qa.get("job_id") != job_id or qa.get("file_sha256") != pdf_sha:
        return False, pdf_sha, "QA gate rejected or PDF SHA-256 mismatch"

    expected_qa_sha = canonical_qa_report_sha256(qa)
    app = qa.get("release_approval")
    if not isinstance(app, dict) and rel_qa_path.is_file():
        try:
            rel_qa = json.loads(rel_qa_path.read_text(encoding="utf-8"))
            if rel_qa.get("job_id") == job_id and rel_qa.get("file_sha256") == pdf_sha:
                app = rel_qa
        except (OSError, ValueError):
            return False, pdf_sha, "release file unreadable"

    if not isinstance(app, dict) or app.get("approved") is not True:
        return False, pdf_sha, "release approval missing or not approved"

    recorded_qa_sha = str(app.get("qa_report_sha256") or qa.get("qa_report_sha256") or "")
    if recorded_qa_sha != expected_qa_sha:
        return False, pdf_sha, "QA report SHA-256 mismatch (QA modified or missing binding)"

    ok_hmac, hmac_err = verify_release_hmac(
        app.get("signature"),
        job_id,
        pdf_sha,
        expected_qa_sha,
        bool(qa.get("passed")),
        bool(app.get("visual_passed", True)),
    )
    if not ok_hmac:
        return False, pdf_sha, hmac_err

    if rel_sup_path.is_file():
        ok_sup, sup_err = verify_release_approval(
            root,
            job_id,
            pdf_sha,
            qa_raw_sha,
            require_approval_file=True,
        )
        if not ok_sup:
            return False, pdf_sha, sup_err

    return True, pdf_sha, "ok"


def _has_uncertain_ledger(root: Path, job_id: str, chat_id: str) -> bool:
    try:
        records = records_at(root / "state" / "published_events.json")
    except (OSError, ValueError):
        return True
    allow_rev = os.getenv("ALP_ALLOW_EDITION_REVISION", "0") == "1"
    for rec in records.values():
        if rec.get("job_id") != job_id:
            continue
        if chat_id and str(rec.get("chat_id")) != str(chat_id):
            continue
        st = rec.get("status")
        if st in {"sending", "uncertain"}:
            return True
        if st == "blocked_revision" and not allow_rev:
            return True
    return False


def deliver_edition(edition_date: str | None = None, *, now: datetime | None = None) -> int:
    """Deliver a QA-verified daily edition within [06:00:00, 07:00:00) IST.

    DRY_RUN behavior:
      - ``DRY_RUN=1`` is preview-only: Stage 22/23 simulate locally without calling
        the Telegram Bot API and NEVER mutate the live publication ledger.
      - ``DRY_RUN=1`` STILL enforces the strict 06:00-07:00 IST window and can
        NEVER enable real sending (``DRY_RUN`` is propagated explicitly as ``"0"``
        or ``"1"`` without mutating ``ALP_HOLD_PUBLISH``).
    """
    ctx = job_context_env("daily", edition_date)
    job_id = ctx["ALP_JOB_ID"]
    ed_date = ctx["ALP_JOB_DATE"]
    root = JOBS_STATE_PATH.parent.parent
    dry_run = os.getenv("DRY_RUN", "0") == "1"
    if dry_run:
        log(f"DRY_RUN=1 active for '{job_id}': preview-only mode; real Telegram sending is disabled")

    hold_active, hold_error = resolve_publish_hold()
    if hold_error or hold_active:
        log_err(f"delivery blocked for '{job_id}': {hold_error or 'ALP_HOLD_PUBLISH=1'}")
        return 1

    in_window, win_reason = delivery_window_status(ed_date, now=now)
    if not in_window:
        if win_reason == "before_window":
            log(f"delivery skipped for '{job_id}': before 06:00:00 IST delivery window")
            return 0
        # At or after 07:00:00 IST (including any next-day delayed runner): block & mark terminal MISSED_DELIVERY_WINDOW
        nb = os.getenv("ALP_PUBLISH_NOT_BEFORE", "06:00")
        na = os.getenv("ALP_PUBLISH_NOT_AFTER", "07:00")
        msg = f"missed {nb}-{na} IST delivery window for '{job_id}' (at/after {na}:00 IST)"
        log_err(f"delivery blocked: {msg}")
        with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
            st = load_jobs_state(strict=False)
            entry_w = st.setdefault(job_id, {"job_id": job_id, "job_type": "daily", "job_date": ed_date})
            mark_missed_delivery_window(entry_w, reason=msg, now=now)
            save_jobs_state(st)
        return 1

    state = load_jobs_state(strict=False)
    entry = state.get(job_id) or {}
    if not entry:
        log_err(f"delivery skipped/failed for '{job_id}': no generated edition in state/jobs.json")
        return 1

    if entry.get("missed_delivery_window") or entry.get("lifecycle_state") == "MISSED_DELIVERY_WINDOW":
        if os.getenv("ALP_ALLOW_EDITION_REVISION", "0") != "1":
            log_err(f"delivery refused for '{job_id}': edition marked MISSED_DELIVERY_WINDOW (no automatic late/next-day delivery)")
            return 1

    if entry.get("recovery_blocked"):
        log_err(f"delivery refused for '{job_id}': recovery_blocked ({entry.get('recovery_blocked')})")
        return 1

    if entry.get("publish_hold") == "review" and os.getenv("ALP_ALLOW_RELEASE_FROM_HOLD", "0") != "1":
        log(f"delivery skipped for '{job_id}': held for human review (publish_hold=review)")
        return 0

    ok_bundle, pdf_sha, reason = _verify_release_bundle(root, job_id)
    if not ok_bundle:
        log_err(f"delivery blocked for '{job_id}': {reason}")
        update_job(job_id, status="failed", error=f"delivery_gate: {reason}",
                   lifecycle_state="FAILED", lifecycle_reason=reason, record_attempt=False)
        return 1

    chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
    if entry.get("status") == "success" and not entry.get("dry_run"):
        issues = publication_issues(root, job_id, pdf_sha, chat_id or None)
        if not issues:
            log(f"'{job_id}' already delivered and pin-verified (DELIVERED); skipping")
            return 0

    if _has_uncertain_ledger(root, job_id, chat_id):
        msg = "publication ledger has uncertain/sending/blocked_revision state; manual review required"
        log_err(f"delivery refused for '{job_id}': {msg}")
        with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
            st = load_jobs_state(strict=True)
            st.setdefault(job_id, {})["recovery_blocked"] = msg
            save_jobs_state(st)
        update_job(job_id, status="failed", error=msg,
                   lifecycle_state="MANUAL_REVIEW_REQUIRED", lifecycle_reason=msg,
                   record_attempt=False)
        return 1

    lease = acquire_run_lease(root, job_id)
    try:
        artifacts = dict(entry.get("artifacts") or {})
        if isinstance(entry.get("window"), dict) and entry["window"].get("start") and entry["window"].get("end"):
            ctx["ALP_WINDOW_START"] = entry["window"]["start"]
            ctx["ALP_WINDOW_END"] = entry["window"]["end"]
        update_job(job_id, status="running", pdf_sha256=pdf_sha,
                   lifecycle_state="DELIVERING", lifecycle_reason="separated_delivery_started",
                   record_attempt=False)

        delivery_stages = (
            ("22_telegram_publisher", "agents/22_telegram_publisher.py", True),
            ("23_telegram_pin_verifier", "agents/23_telegram_pin_verifier.py", True),
            ("24_final_health_audit", "agents/24_final_health_audit.py", True),
        )
        for st_name, st_script, critical in delivery_stages:
            ok, msg = run_stage(st_name, st_script, critical, extra_env=ctx)
            if not ok:
                is_uncertain = _has_uncertain_ledger(root, job_id, chat_id)
                lc = "MANUAL_REVIEW_REQUIRED" if is_uncertain else "FAILED"
                if is_uncertain:
                    with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
                        st = load_jobs_state(strict=True)
                        st.setdefault(job_id, {})["recovery_blocked"] = f"{st_name} uncertain outcome"
                        save_jobs_state(st)
                update_job(job_id, status="failed", error=f"{st_name}: {msg}",
                           lifecycle_state=lc, lifecycle_reason=f"{st_name} failed",
                           record_attempt=False)
                with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
                    st = load_jobs_state(strict=True)
                    st[job_id]["failed_stage"] = st_name
                    save_jobs_state(st)
                log_err(f"delivery failed at {st_name} for '{job_id}': {msg}")
                return 1
            try:
                artifacts = capture(root, job_id, st_name, artifacts)
            except (ValueError, OSError) as exc:
                log_err(f"delivery artifact capture warning at {st_name}: {exc}")
            update_job(job_id, status="running", last_stage=st_name, artifacts=artifacts,
                       lifecycle_state=("READY_FOR_DELIVERY" if dry_run else ("DELIVERED" if st_name == "24_final_health_audit" else "DELIVERING")),
                       record_attempt=False)

        if dry_run:
            update_job(job_id, status="awaiting_publish", pdf_sha256=pdf_sha,
                       lifecycle_state="READY_FOR_DELIVERY", lifecycle_reason="dry_run_delivery_preview_only",
                       record_attempt=False)
            log(f"delivery DRY_RUN preview complete for '{job_id}' (no Telegram send; stays READY_FOR_DELIVERY)")
            return 0

        with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
            st = load_jobs_state(strict=True)
            st[job_id].pop("publish_hold", None)
            st[job_id]["delivered_at"] = datetime.now(timezone.utc).isoformat()
            save_jobs_state(st)
        update_job(job_id, status="success", pdf_sha256=pdf_sha,
                   lifecycle_state="DELIVERED", lifecycle_reason="telegram_delivered_and_pin_verified",
                   record_attempt=False)
        log(f"delivery SUCCESS for '{job_id}' (DELIVERED)")
        return 0
    finally:
        release_run_lease(root, job_id, owner_run_id=lease.get("owner_run_id"))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Deliver QA-verified daily edition to Telegram (06:00-07:00 IST)")
    p.add_argument("--date", default=None, help="Edition date (YYYY-MM-DD, default today IST)")
    args = p.parse_args(argv)
    return deliver_edition(args.date)


if __name__ == "__main__":
    raise SystemExit(main())
